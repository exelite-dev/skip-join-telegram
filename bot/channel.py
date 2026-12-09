"""Private-channel "fast mode": post media into a channel, then auto-delete."""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from telethon import TelegramClient
from telethon.errors import FloodWaitError

from bot.store import Store

logger = logging.getLogger(__name__)


def channel_message_link(channel_id: int | str, message_id: int) -> str | None:
    """Deep link to a channel message (works for members of the channel)."""
    if isinstance(channel_id, str):
        name = channel_id.lstrip("@")
        return f"https://t.me/{name}/{message_id}" if name and not name.lstrip("-").isdigit() else None
    text = str(channel_id)
    if text.startswith("-100"):
        return f"https://t.me/c/{text[4:]}/{message_id}"
    return None


def parse_channel_id(raw: str | None) -> int | str | None:
    """'-1001234567890' -> int, '@name' -> '@name', '' -> None."""
    raw = (raw or "").strip()
    if not raw:
        return None
    if raw.lstrip("-").isdigit():
        value = int(raw)
        # Users often paste the bare id without the -100 prefix.
        if value > 0:
            value = int(f"-100{value}")
        return value
    return raw if raw.startswith("@") else f"@{raw}"


class ChannelVault:
    """Posts to / deletes from the vault channel."""

    def __init__(self, bot: Bot, userbot: TelegramClient, channel_id: int | str,
                 store: Store, invite_link: str | None = None) -> None:
        self.bot = bot
        self.userbot = userbot
        self.channel_id = channel_id
        self.store = store
        self._invite = invite_link or None
        self._entity = None
        self.ready = False

    async def check(self) -> str:
        """Verify bot admin + userbot access. Returns a human-readable report; sets .ready."""
        problems: list[str] = []
        try:
            me = await self.bot.get_me()
            member = await self.bot.get_chat_member(self.channel_id, me.id)
            if member.status not in ("administrator", "creator"):
                problems.append("ربات در کانال ادمین نیست")
        except TelegramAPIError as exc:
            problems.append(f"ربات به کانال دسترسی ندارد ({exc.__class__.__name__})")
        try:
            await self._userbot_entity()
        except Exception as exc:  # noqa: BLE001 - report any resolution failure
            problems.append(f"یوزربات (اکانت Maddison) کانال را پیدا نکرد: {exc.__class__.__name__}")
        self.ready = not problems
        return "OK" if self.ready else "؛ ".join(problems)

    async def _userbot_entity(self):
        if self._entity is not None:
            return self._entity
        try:
            self._entity = await self.userbot.get_input_entity(self.channel_id)
        except ValueError:
            await self.userbot.get_dialogs()  # populate entity cache
            self._entity = await self.userbot.get_input_entity(self.channel_id)
        return self._entity

    async def invite_link(self) -> str | None:
        if self._invite:
            return self._invite
        if isinstance(self.channel_id, str):
            return f"https://t.me/{self.channel_id.lstrip('@')}"
        with suppress(TelegramAPIError):
            self._invite = await self.bot.export_chat_invite_link(self.channel_id)
        return self._invite

    async def post(self, messages: list[object]) -> list[int]:
        """Server-side copy of Telethon messages into the channel (no download). Returns ids."""
        entity = await self._userbot_entity()
        ids: list[int] = []
        for msg in messages:
            for attempt in range(3):
                try:
                    sent = await self.userbot.send_message(entity, msg)
                    ids.append(sent.id)
                    break
                except FloodWaitError as err:
                    await asyncio.sleep(min(err.seconds + 1, 120))
                except Exception:
                    logger.exception("Posting to channel failed")
                    if attempt == 2:
                        if ids:
                            with suppress(Exception):
                                await self.delete_ids(ids)
                        raise
                    await asyncio.sleep(1)
            await asyncio.sleep(0.4)
        return ids

    async def delete_ids(self, ids: list[int]) -> bool:
        """Delete channel messages, bot first, userbot fallback."""
        ok = True
        for i in range(0, len(ids), 100):
            chunk = ids[i:i + 100]
            try:
                await self.bot.delete_messages(self.channel_id, chunk)
            except TelegramAPIError as exc:
                logger.warning("Bot delete failed (%s); trying userbot", exc)
                try:
                    await self.userbot.delete_messages(await self._userbot_entity(), chunk)
                except Exception:
                    logger.exception("Userbot delete failed")
                    ok = False
        return ok

    async def delete_post(self, post_id: str) -> bool:
        post = self.store.get_post(post_id)
        if not post:
            return False
        if await self.delete_ids(post["ids"]):
            self.store.pop_post(post_id)
            return True
        return False

    async def purge_all(self) -> int:
        count = 0
        for pid in list(self.store.data["posts"]):
            if await self.delete_post(pid):
                count += 1
        return count

    async def cleanup_loop(self, interval: float = 60.0) -> None:
        """Delete every post older than the TTL (default 24h), forever."""
        while True:
            try:
                for pid in self.store.expired_post_ids():
                    await self.delete_post(pid)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Channel cleanup iteration failed")
            await asyncio.sleep(interval)
