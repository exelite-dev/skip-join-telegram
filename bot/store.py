"""Persistent JSON state for the bot: users, VIP, bans, channel posts, codes, settings.

All access happens on the single asyncio event loop, so no locking is needed.
Writes are atomic (temp file + os.replace) so a crash never corrupts the file.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_SETTINGS: dict[str, Any] = {
    "maintenance": False,        # only admins can use the bot
    "default_mode": "fast",      # "fast" (channel) | "slow" (streaming)
    "free_daily_limit": 3,       # requests/day for normal users
    "vip_daily_limit": 30,       # requests/day for VIP users
    "post_ttl_seconds": 24 * 3600,
}

MODES = ("fast", "slow")


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


@dataclass
class QuotaResult:
    allowed: bool
    used: int
    limit: int  # -1 = unlimited


class Store:
    """Small JSON database."""

    def __init__(self, path: str | Path = "data/bot_state.json", clock=time.time) -> None:
        self.path = Path(path)
        self._clock = clock
        self.data: dict[str, Any] = {
            "users": {},      # str(uid) -> user dict
            "posts": {},      # post_id -> post dict
            "codes": {},      # code -> {"days": int, "created": ts, "used_by": uid|None}
            "settings": dict(DEFAULT_SETTINGS),
            "stats": {"requests": 0, "success": 0, "failed": 0, "deleted_posts": 0},
        }
        self._load()

    # ── persistence ──────────────────────────────────────────────────────
    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            backup = self.path.with_suffix(f".corrupt-{int(self._clock())}")
            logger.error("State file unreadable (%s); moving to %s", exc, backup)
            with_suppress = self.path
            try:
                os.replace(with_suppress, backup)
            except OSError:
                pass
            return
        if not isinstance(loaded, dict):
            return
        for key, value in loaded.items():
            if key == "settings" and isinstance(value, dict):
                self.data["settings"].update(value)
            elif key in self.data and isinstance(value, type(self.data[key])):
                self.data[key] = value

    def save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError as exc:
            logger.error("Could not save state: %s", exc)

    # ── settings ─────────────────────────────────────────────────────────
    def setting(self, key: str) -> Any:
        return self.data["settings"].get(key, DEFAULT_SETTINGS[key])

    def set_setting(self, key: str, value: Any) -> None:
        if key not in DEFAULT_SETTINGS:
            raise KeyError(key)
        self.data["settings"][key] = value
        self.save()

    # ── users ────────────────────────────────────────────────────────────
    def touch_user(self, uid: int, name: str = "", username: str | None = None) -> dict[str, Any]:
        now = self._clock()
        users = self.data["users"]
        user = users.get(str(uid))
        is_new = user is None
        if is_new:
            user = {
                "id": uid, "first_seen": now, "banned": False, "vip_until": 0.0,
                "mode": None, "day": _today(), "used_today": 0, "total": 0,
                "name": "", "username": None,
            }
            users[str(uid)] = user
        user["last_seen"] = now
        if name:
            user["name"] = name[:64]
        user["username"] = username
        if is_new:
            self.save()
        return user

    def get_user(self, uid: int) -> dict[str, Any] | None:
        return self.data["users"].get(str(uid))

    def is_banned(self, uid: int) -> bool:
        user = self.get_user(uid)
        return bool(user and user.get("banned"))

    def set_banned(self, uid: int, banned: bool) -> None:
        user = self.touch_user(uid)
        user["banned"] = banned
        self.save()

    def is_vip(self, uid: int) -> bool:
        user = self.get_user(uid)
        return bool(user and user.get("vip_until", 0) > self._clock())

    def vip_remaining(self, uid: int) -> float:
        user = self.get_user(uid)
        if not user:
            return 0.0
        return max(0.0, user.get("vip_until", 0) - self._clock())

    def grant_vip(self, uid: int, days: float) -> float:
        """Add days to VIP (extends active VIP). Negative days shorten. Returns new expiry ts."""
        user = self.touch_user(uid)
        now = self._clock()
        base = max(user.get("vip_until", 0), now)
        user["vip_until"] = max(0.0, base + days * 86400)
        if user["vip_until"] <= now:
            user["vip_until"] = 0.0
        self.save()
        return user["vip_until"]

    def revoke_vip(self, uid: int) -> None:
        user = self.touch_user(uid)
        user["vip_until"] = 0.0
        self.save()

    def user_mode(self, uid: int) -> str:
        user = self.get_user(uid)
        mode = user.get("mode") if user else None
        return mode if mode in MODES else self.setting("default_mode")

    def set_user_mode(self, uid: int, mode: str) -> None:
        if mode not in MODES:
            raise ValueError(mode)
        self.touch_user(uid)["mode"] = mode
        self.save()

    def daily_limit(self, uid: int) -> int:
        return int(self.setting("vip_daily_limit" if self.is_vip(uid) else "free_daily_limit"))

    def _roll_day(self, user: dict[str, Any]) -> None:
        if user.get("day") != _today():
            user["day"] = _today()
            user["used_today"] = 0

    def quota_status(self, uid: int) -> QuotaResult:
        user = self.touch_user(uid)
        self._roll_day(user)
        limit = self.daily_limit(uid)
        used = int(user["used_today"])
        return QuotaResult(limit < 0 or used < limit, used, limit)

    def consume_quota(self, uid: int) -> QuotaResult:
        res = self.quota_status(uid)
        if not res.allowed:
            return res
        user = self.get_user(uid)
        assert user is not None
        user["used_today"] += 1
        user["total"] += 1
        self.data["stats"]["requests"] += 1
        self.save()
        return QuotaResult(True, res.used + 1, res.limit)

    def refund_quota(self, uid: int) -> None:
        user = self.get_user(uid)
        if user and user.get("used_today", 0) > 0:
            user["used_today"] -= 1
            user["total"] = max(0, user["total"] - 1)
            self.save()

    def record_outcome(self, success: bool) -> None:
        self.data["stats"]["success" if success else "failed"] += 1
        self.save()

    # ── redeem codes ─────────────────────────────────────────────────────
    def create_code(self, days: int) -> str:
        if days <= 0:
            raise ValueError("days must be positive")
        code = "VIP-" + secrets.token_hex(4).upper()
        self.data["codes"][code] = {"days": days, "created": self._clock(), "used_by": None}
        self.save()
        return code

    def redeem_code(self, uid: int, code: str) -> int | None:
        """Return granted days, or None if the code is invalid/used."""
        entry = self.data["codes"].get(code.strip().upper())
        if not entry or entry.get("used_by") is not None:
            return None
        entry["used_by"] = uid
        entry["used_at"] = self._clock()
        self.grant_vip(uid, entry["days"])  # saves
        return int(entry["days"])

    # ── channel posts ────────────────────────────────────────────────────
    def add_post(self, owner: int, message_ids: list[int]) -> str:
        post_id = secrets.token_hex(4)
        self.data["posts"][post_id] = {
            "owner": owner, "ids": list(message_ids),
            "created": self._clock(), "kept": False,
        }
        self.save()
        return post_id

    def get_post(self, post_id: str) -> dict[str, Any] | None:
        return self.data["posts"].get(post_id)

    def mark_kept(self, post_id: str) -> bool:
        post = self.get_post(post_id)
        if not post:
            return False
        post["kept"] = True
        self.save()
        return True

    def pop_post(self, post_id: str) -> dict[str, Any] | None:
        post = self.data["posts"].pop(post_id, None)
        if post is not None:
            self.data["stats"]["deleted_posts"] += 1
            self.save()
        return post

    def expired_post_ids(self) -> list[str]:
        ttl = float(self.setting("post_ttl_seconds"))
        cutoff = self._clock() - ttl
        return [pid for pid, p in self.data["posts"].items() if p["created"] <= cutoff]

    # ── stats ────────────────────────────────────────────────────────────
    def summary(self) -> dict[str, Any]:
        now = self._clock()
        users = list(self.data["users"].values())
        day_ago = now - 86400
        return {
            "users": len(users),
            "vip": sum(1 for u in users if u.get("vip_until", 0) > now),
            "banned": sum(1 for u in users if u.get("banned")),
            "active_24h": sum(1 for u in users if u.get("last_seen", 0) >= day_ago),
            "posts": len(self.data["posts"]),
            "codes_free": sum(1 for c in self.data["codes"].values() if c.get("used_by") is None),
            **self.data["stats"],
        }

    def all_user_ids(self, include_banned: bool = False) -> list[int]:
        return [
            int(u["id"]) for u in self.data["users"].values()
            if include_banned or not u.get("banned")
        ]


def format_remaining(seconds: float) -> str:
    """Human Persian duration."""
    if seconds <= 0:
        return "منقضی"
    delta = timedelta(seconds=int(seconds))
    days, rem = delta.days, delta.seconds
    hours = rem // 3600
    minutes = (rem % 3600) // 60
    parts = []
    if days:
        parts.append(f"{days} روز")
    if hours:
        parts.append(f"{hours} ساعت")
    if not days and minutes:
        parts.append(f"{minutes} دقیقه")
    return " و ".join(parts) or "کمتر از یک دقیقه"
