"""Shared runtime dependencies for the bot handlers."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from telethon import TelegramClient

from bot.store import Store

if TYPE_CHECKING:  # pragma: no cover
    from bot.channel import ChannelVault


@dataclass
class Deps:
    store: Store
    admins: set[int] = field(default_factory=set)
    userbot: TelegramClient | None = None
    vault: "ChannelVault | None" = None
    vault_status: str = "کانال تنظیم نشده (CHANNEL_ID در .env)"
    force_join_channel: int | str | None = None
    force_join_url: str | None = None

    def is_admin(self, uid: int) -> bool:
        return uid in self.admins


# Populated by bot.main.main() (and by tests).
deps: Deps | None = None


def get_deps() -> Deps:
    if deps is None:
        raise RuntimeError("Bot dependencies not initialised")
    return deps


def set_deps(value: Deps) -> None:
    global deps
    deps = value


def parse_admin_ids(raw: str | None) -> set[int]:
    out: set[int] = set()
    for part in (raw or "").replace(";", ",").split(","):
        part = part.strip()
        if part.lstrip("-").isdigit():
            out.add(int(part))
    return out
