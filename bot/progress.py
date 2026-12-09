"""Custom ProgressReporter adapter that works with aiogram Bot API messages."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from html import escape

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest


@dataclass
class BotProgressReporter:
    """Update a bot message with live delivery progress (aiogram-compatible)."""

    bot: Bot
    chat_id: int
    message_id: int
    task_id: str = ""
    events: list[str] = field(default_factory=list)
    last_title: str = "[⏳ Delivery in progress]"
    sent_count: int | None = None
    _edit_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def _render(self, is_active: bool) -> str:
        body = escape("\n".join(self.events))
        footer = (
            f"\n\n<b>[Sent Content Count]</b>: {self.sent_count} message(s)"
            if self.sent_count is not None
            else ""
        )
        tip = "\n\n💡 <i>برای لغو <code>/cancel</code> بفرست</i>" if is_active else ""
        return f"<b>{self.last_title}</b>\n<pre>{body}</pre>{footer}{tip}"

    async def _safe_edit(self, text: str) -> None:
        async with self._edit_lock:
            for _ in range(3):
                try:
                    await self.bot.edit_message_text(
                        chat_id=self.chat_id,
                        message_id=self.message_id,
                        text=text,
                        parse_mode="HTML",
                    )
                    return
                except TelegramBadRequest as e:
                    if "message is not modified" in str(e).lower():
                        return
                    logging.debug("Edit failed: %s", e)
                    return
                except Exception as e:
                    logging.debug("Progress edit error: %s", e)
                    await asyncio.sleep(1)

    async def report(
        self,
        event: str,
        *,
        failed: bool = False,
        success: bool = False,
        cancelled: bool = False,
        in_place: bool = False,
        sent_count: int | None = None,
    ) -> None:
        is_active = not (failed or success or cancelled)

        if cancelled:
            self.last_title = "[⊘ Delivery cancelled]"
        elif failed:
            self.last_title = "[❌ Delivery failed]"
        elif success:
            self.last_title = "[✅ Delivery completed]"
        else:
            self.last_title = "[⏳ Delivery in progress]"

        if sent_count is not None:
            self.sent_count = sent_count

        if in_place and self.events:
            self.events[-1] = event
        else:
            self.events.append(event)

        text = self._render(is_active=is_active)
        await self._safe_edit(text)

    def get_rendered_text(self) -> str:
        return "\n".join(self.events)
