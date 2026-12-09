"""Slow mode: stream media from Telethon straight into the Bot API upload.

Nothing is written to disk and the file is never held fully in RAM: chunks
coming from ``client.iter_download`` are piped into the HTTP upload.
Bot API limit is 50 MB per file; larger files are reported back as
``too_large`` so the caller can use the channel (fast mode) instead.
"""

from __future__ import annotations

import asyncio
import logging
import mimetypes
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass, field

from aiogram import Bot
from aiogram.types import InputFile
from telethon import TelegramClient

logger = logging.getLogger(__name__)

BOT_API_MAX_BYTES = 50 * 1024 * 1024
CHUNK_SIZE = 512 * 1024  # iter_download request size (must be multiple of 4096, <=1MB)


@dataclass
class SendReport:
    sent: int = 0
    too_large: list[object] = field(default_factory=list)
    failed: int = 0


def _guess_filename(msg: object, index: int) -> str:
    media = getattr(msg, "media", None)
    if media is None:
        return f"file_{index}.txt"
    doc = getattr(media, "document", None)
    if doc:
        for attr in getattr(doc, "attributes", []) or []:
            name = getattr(attr, "file_name", None)
            if name:
                return name
        mime = getattr(doc, "mime_type", "") or ""
        return f"file_{index}{mimetypes.guess_extension(mime) or ''}"
    if getattr(media, "photo", None):
        return f"photo_{index}.jpg"
    return f"file_{index}.bin"


def _media_size(msg: object) -> int:
    doc = getattr(getattr(msg, "media", None), "document", None)
    return int(getattr(doc, "size", 0) or 0) if doc else 0


def _doc_mime(msg: object) -> str:
    doc = getattr(getattr(msg, "media", None), "document", None)
    return (getattr(doc, "mime_type", "") or "") if doc else ""


def _is_animation(msg: object) -> bool:
    doc = getattr(getattr(msg, "media", None), "document", None)
    return any(type(a).__name__ == "DocumentAttributeAnimated" for a in getattr(doc, "attributes", []) or [])


class TelethonStream(InputFile):
    """aiogram InputFile that pulls chunks from Telethon on demand."""

    def __init__(self, client: TelegramClient, msg: object, filename: str) -> None:
        super().__init__(filename=filename)
        self._client = client
        self._msg = msg

    async def read(self, bot: Bot) -> AsyncGenerator[bytes, None]:
        async for chunk in self._client.iter_download(self._msg.media, request_size=CHUNK_SIZE):
            yield bytes(chunk)


async def _send_media(bot: Bot, chat_id: int, msg: object, file: InputFile, caption: str | None) -> None:
    mime = _doc_mime(msg)
    doc = getattr(getattr(msg, "media", None), "document", None)
    if not doc:
        await bot.send_photo(chat_id=chat_id, photo=file, caption=caption)
    elif _is_animation(msg):
        await bot.send_animation(chat_id=chat_id, animation=file, caption=caption)
    elif mime.startswith("video/"):
        await bot.send_video(chat_id=chat_id, video=file, caption=caption, supports_streaming=True)
    elif mime.startswith("audio/"):
        await bot.send_audio(chat_id=chat_id, audio=file, caption=caption)
    elif mime.startswith("image/") and "gif" not in mime and _media_size(msg) < 10 * 1024 * 1024:
        await bot.send_photo(chat_id=chat_id, photo=file, caption=caption)
    else:
        await bot.send_document(chat_id=chat_id, document=file, caption=caption)


async def send_messages_to_user(
    bot: Bot,
    client: TelegramClient,
    chat_id: int,
    messages: list[object],
    progress=None,
    cancel_check: Callable[[], bool] | None = None,
) -> SendReport:
    """Stream each message to the user via the Bot API."""
    report = SendReport()
    for idx, msg in enumerate(messages, start=1):
        if cancel_check and cancel_check():
            break
        raw_text = getattr(msg, "raw_text", "") or getattr(msg, "message", "") or ""
        media = getattr(msg, "media", None)

        if not media:
            if raw_text.strip():
                try:
                    await bot.send_message(chat_id=chat_id, text=raw_text, parse_mode=None)
                    report.sent += 1
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Failed to send text: %s", exc)
                    report.failed += 1
            continue

        if getattr(msg, "noforwards", False):
            logger.info("Skipping protected message")
            continue

        size = _media_size(msg)
        if size > BOT_API_MAX_BYTES:
            report.too_large.append(msg)
            continue

        filename = _guess_filename(msg, idx)
        caption = raw_text[:1024] if raw_text else None
        if progress:
            await progress.report(f"[📤] ارسال {idx}/{len(messages)}: {filename}")

        try:
            await _send_media(bot, chat_id, msg, TelethonStream(client, msg, filename), caption)
            report.sent += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning("Streaming send failed for %s: %s; retrying as document", filename, exc)
            try:
                await bot.send_document(
                    chat_id=chat_id, document=TelethonStream(client, msg, filename), caption=caption
                )
                report.sent += 1
            except Exception as exc2:  # noqa: BLE001
                logger.warning("Fallback send failed: %s", exc2)
                report.failed += 1

        await asyncio.sleep(0.3)
    return report
