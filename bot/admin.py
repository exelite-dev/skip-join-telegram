"""Admin panel (/admin) — inline-keyboard driven, Persian UI."""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from html import escape

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import BaseFilter, Command
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from bot.context import get_deps
from bot.store import format_remaining

logger = logging.getLogger(__name__)

router = Router(name="admin")


@dataclass
class Pending:
    action: str
    created: float
    payload: int = 0


# admin_id -> awaiting-input state
pending: dict[int, Pending] = {}
PENDING_TTL = 600.0

PROMPTS = {
    "vip_add": "💎 <b>افزودن VIP</b>\nآیدی عددی و تعداد روز را با فاصله بفرست.\nمثال: <code>123456789 30</code>",
    "vip_del": "➖ <b>حذف VIP</b>\nآیدی عددی کاربر را بفرست.",
    "ban": "🚫 <b>مسدود کردن</b>\nآیدی عددی کاربر را بفرست.",
    "unban": "✅ <b>رفع مسدودی</b>\nآیدی عددی کاربر را بفرست.",
    "user": "🔎 <b>اطلاعات کاربر</b>\nآیدی عددی کاربر را بفرست.",
    "gencode": "🎟 <b>ساخت کد VIP</b>\nتعداد روز اعتبار را بفرست. برای چند کد: <code>30 5</code> (۳۰ روزه، ۵ تا)",
    "broadcast": "📣 <b>پیام همگانی</b>\nپیام (متن، عکس، ویدیو، ...) را بفرست تا برای همه کاربران ارسال شود.",
    "set_free_limit": "🔢 سقف روزانه <b>کاربران عادی</b> را بفرست (۰ = بدون درخواست، -۱ = نامحدود).",
    "set_vip_limit": "🔢 سقف روزانه <b>کاربران VIP</b> را بفرست (-۱ = نامحدود).",
    "set_ttl": "⏱ مدت نگهداری پست‌های کانال را به <b>ساعت</b> بفرست (۱ تا ۷۲).",
}


# ── helpers ──────────────────────────────────────────────────────────────

class IsAdmin(BaseFilter):
    async def __call__(self, event: Message | CallbackQuery) -> bool:
        user = event.from_user
        return bool(user and get_deps().is_admin(user.id))


class HasPending(BaseFilter):
    async def __call__(self, message: Message) -> bool:
        user = message.from_user
        if not user:
            return False
        state = pending.get(user.id)
        if not state or state.action == "broadcast_confirm":
            return False
        if time.time() - state.created > PENDING_TTL:
            pending.pop(user.id, None)
            return False
        return True


def _kb(rows: list[list[tuple[str, str]]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows
    ])


def panel_kb() -> InlineKeyboardMarkup:
    return _kb([
        [("📊 آمار", "adm:stats"), ("👥 کاربران", "adm:users")],
        [("💎 افزودن VIP", "adm:ask:vip_add"), ("➖ حذف VIP", "adm:ask:vip_del")],
        [("🚫 مسدود", "adm:ask:ban"), ("✅ رفع مسدودی", "adm:ask:unban")],
        [("🔎 اطلاعات کاربر", "adm:ask:user"), ("🎟 ساخت کد VIP", "adm:ask:gencode")],
        [("📣 پیام همگانی", "adm:ask:broadcast"), ("📡 وضعیت کانال", "adm:channel")],
        [("⚙️ تنظیمات", "adm:settings"), ("🧹 پاکسازی کانال", "adm:purge")],
    ])


def _fmt_date(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else "—"


def _user_label(user: dict) -> str:
    name = escape(user.get("name") or "—")
    uname = f" @{escape(user['username'])}" if user.get("username") else ""
    return f"{name}{uname} (<code>{user['id']}</code>)"


def render_stats() -> str:
    d = get_deps()
    s = d.store.summary()
    from bot import main as bot_main  # lazy: avoids circular import

    return (
        "📊 <b>آمار ربات</b>\n\n"
        f"👥 کاربران: <b>{s['users']}</b>  (فعال ۲۴ساعت: {s['active_24h']})\n"
        f"💎 VIP فعال: <b>{s['vip']}</b>\n"
        f"🚫 مسدود: <b>{s['banned']}</b>\n\n"
        f"📨 کل درخواست‌ها: <b>{s['requests']}</b>\n"
        f"✅ موفق: {s['success']}   ❌ ناموفق: {s['failed']}\n\n"
        f"🗂 پست‌های فعال در کانال: <b>{s['posts']}</b>  (حذف‌شده: {s['deleted_posts']})\n"
        f"🎟 کدهای VIP استفاده‌نشده: {s['codes_free']}\n"
        f"🔄 صف: {bot_main.task_queue.qsize()}  |  در حال پردازش: {len(bot_main.active_tasks)}"
    )


def render_settings() -> tuple[str, InlineKeyboardMarkup]:
    st = get_deps().store
    maint = st.setting("maintenance")
    mode = st.setting("default_mode")
    ttl_h = int(st.setting("post_ttl_seconds")) // 3600
    text = (
        "⚙️ <b>تنظیمات</b>\n\n"
        f"🛠 حالت تعمیر: <b>{'روشن' if maint else 'خاموش'}</b>\n"
        f"🚀 حالت پیش‌فرض ارسال: <b>{'سریع (کانال)' if mode == 'fast' else 'کند (مستقیم)'}</b>\n"
        f"👤 سقف روزانه عادی: <b>{st.setting('free_daily_limit')}</b>\n"
        f"💎 سقف روزانه VIP: <b>{st.setting('vip_daily_limit')}</b>\n"
        f"⏱ نگهداری پست کانال: <b>{ttl_h} ساعت</b>"
    )
    kb = _kb([
        [(f"🛠 تعمیر: {'خاموش کن' if maint else 'روشن کن'}", "adm:toggle:maintenance")],
        [("🚀 تغییر حالت پیش‌فرض", "adm:toggle:mode")],
        [("👤 سقف عادی", "adm:ask:set_free_limit"), ("💎 سقف VIP", "adm:ask:set_vip_limit")],
        [("⏱ مدت نگهداری", "adm:ask:set_ttl")],
        [("🔙 بازگشت", "adm:home")],
    ])
    return text, kb


def render_user(uid: int) -> str:
    st = get_deps().store
    user = st.get_user(uid)
    if not user:
        return "❌ کاربری با این آیدی پیدا نشد."
    vip = st.vip_remaining(uid)
    q = st.quota_status(uid)
    limit = "نامحدود" if q.limit < 0 else str(q.limit)
    return (
        f"🔎 <b>{_user_label(user)}</b>\n\n"
        f"💎 VIP: <b>{('تا ' + _fmt_date(user['vip_until']) + ' (' + format_remaining(vip) + ')') if vip else 'ندارد'}</b>\n"
        f"🚫 مسدود: <b>{'بله' if user.get('banned') else 'خیر'}</b>\n"
        f"📨 امروز: {q.used}/{limit}   |   کل: {user.get('total', 0)}\n"
        f"🚀 حالت: {st.user_mode(uid)}\n"
        f"📅 عضویت: {_fmt_date(user.get('first_seen', 0))}\n"
        f"👀 آخرین فعالیت: {_fmt_date(user.get('last_seen', 0))}"
    )


# ── entry points ─────────────────────────────────────────────────────────

@router.message(Command("admin"), IsAdmin())
async def cmd_admin(msg: Message) -> None:
    pending.pop(msg.from_user.id, None)
    await msg.answer("🛡 <b>پنل مدیریت</b>\nیکی از گزینه‌ها را انتخاب کن:", reply_markup=panel_kb())


@router.message(Command("admin"))
async def cmd_admin_denied(msg: Message) -> None:
    await msg.answer("⛔ دسترسی نداری.")


@router.callback_query(F.data.startswith("adm:"), ~IsAdmin())
async def cb_denied(cq: CallbackQuery) -> None:
    await cq.answer("⛔ دسترسی نداری.", show_alert=True)


async def _edit(cq: CallbackQuery, text: str, kb: InlineKeyboardMarkup | None = None) -> None:
    with suppress(TelegramAPIError):
        await cq.message.edit_text(text, reply_markup=kb)


@router.callback_query(F.data == "adm:home", IsAdmin())
async def cb_home(cq: CallbackQuery) -> None:
    pending.pop(cq.from_user.id, None)
    await _edit(cq, "🛡 <b>پنل مدیریت</b>\nیکی از گزینه‌ها را انتخاب کن:", panel_kb())
    await cq.answer()


@router.callback_query(F.data == "adm:stats", IsAdmin())
async def cb_stats(cq: CallbackQuery) -> None:
    await _edit(cq, render_stats(), _kb([[("🔄 تازه‌سازی", "adm:stats"), ("🔙 بازگشت", "adm:home")]]))
    await cq.answer()


@router.callback_query(F.data == "adm:users", IsAdmin())
async def cb_users(cq: CallbackQuery) -> None:
    st = get_deps().store
    users = sorted(st.data["users"].values(), key=lambda u: u.get("last_seen", 0), reverse=True)[:15]
    lines = ["👥 <b>آخرین کاربران</b>\n"]
    for u in users:
        tag = "💎" if st.is_vip(u["id"]) else ("🚫" if u.get("banned") else "👤")
        lines.append(f"{tag} {_user_label(u)}")
    if not users:
        lines.append("هنوز کاربری نیست.")
    await _edit(cq, "\n".join(lines), _kb([[("🔙 بازگشت", "adm:home")]]))
    await cq.answer()


@router.callback_query(F.data == "adm:channel", IsAdmin())
async def cb_channel(cq: CallbackQuery) -> None:
    d = get_deps()
    if d.vault:
        d.vault_status = await d.vault.check()
    status = "✅ آماده" if d.vault and d.vault.ready else f"❌ {escape(d.vault_status)}"
    link = await d.vault.invite_link() if d.vault else None
    text = (
        "📡 <b>وضعیت کانال</b>\n\n"
        f"وضعیت: {status}\n"
        f"لینک دعوت: {escape(link) if link else '—'}\n"
        f"پست‌های فعال: {len(d.store.data['posts'])}\n\n"
        "<i>شرط کار کردن: ربات و اکانت یوزربات هر دو ادمین کانال باشند (حق ارسال و حذف پیام).</i>"
    )
    await _edit(cq, text, _kb([[("🔄 بررسی دوباره", "adm:channel"), ("🔙 بازگشت", "adm:home")]]))
    await cq.answer()


@router.callback_query(F.data == "adm:purge", IsAdmin())
async def cb_purge(cq: CallbackQuery) -> None:
    await _edit(
        cq, "🧹 همه پست‌های فعال کانال حذف شوند؟",
        _kb([[("✅ بله، حذف کن", "adm:purge_yes"), ("❌ نه", "adm:home")]]),
    )
    await cq.answer()


@router.callback_query(F.data == "adm:purge_yes", IsAdmin())
async def cb_purge_yes(cq: CallbackQuery) -> None:
    d = get_deps()
    if not d.vault:
        await cq.answer("کانال تنظیم نشده.", show_alert=True)
        return
    await cq.answer("در حال حذف...")
    count = await d.vault.purge_all()
    await _edit(cq, f"🧹 <b>{count}</b> پست حذف شد.", _kb([[("🔙 بازگشت", "adm:home")]]))


@router.callback_query(F.data == "adm:settings", IsAdmin())
async def cb_settings(cq: CallbackQuery) -> None:
    text, kb = render_settings()
    await _edit(cq, text, kb)
    await cq.answer()


@router.callback_query(F.data.startswith("adm:toggle:"), IsAdmin())
async def cb_toggle(cq: CallbackQuery) -> None:
    st = get_deps().store
    what = cq.data.split(":", 2)[2]
    if what == "maintenance":
        st.set_setting("maintenance", not st.setting("maintenance"))
    elif what == "mode":
        st.set_setting("default_mode", "slow" if st.setting("default_mode") == "fast" else "fast")
    text, kb = render_settings()
    await _edit(cq, text, kb)
    await cq.answer("ذخیره شد ✅")


@router.callback_query(F.data.startswith("adm:ask:"), IsAdmin())
async def cb_ask(cq: CallbackQuery) -> None:
    action = cq.data.split(":", 2)[2]
    if action not in PROMPTS:
        await cq.answer("نامعتبر", show_alert=True)
        return
    pending[cq.from_user.id] = Pending(action=action, created=time.time())
    await _edit(cq, PROMPTS[action], _kb([[("❌ انصراف", "adm:home")]]))
    await cq.answer()


# ── pending-input handler ────────────────────────────────────────────────

def _parse_ints(text: str, count: int) -> list[int] | None:
    parts = text.replace("،", " ").split()
    if len(parts) < count:
        return None
    try:
        return [int(p) for p in parts[:count]]
    except ValueError:
        return None


@router.message(IsAdmin(), HasPending())
async def on_pending_input(msg: Message, bot: Bot) -> None:
    uid = msg.from_user.id
    state = pending[uid]
    st = get_deps().store
    text = (msg.text or "").strip()
    back = _kb([[("🛡 پنل", "adm:home")]])

    # A new slash-command cancels the pending prompt and runs normally.
    if text.startswith("/") and state.action != "broadcast":
        pending.pop(uid, None)
        await msg.answer("↩️ عملیات قبلی لغو شد. دستور را دوباره بفرست.")
        return

    action = state.action
    if action == "broadcast":
        pending.pop(uid, None)
        total = len(st.all_user_ids())
        pending[uid] = Pending(action="broadcast_confirm", created=time.time(), payload=msg.message_id)
        await msg.answer(
            f"📣 این پیام برای <b>{total}</b> کاربر ارسال شود؟",
            reply_markup=_kb([[("✅ ارسال", "adm:bc_yes"), ("❌ انصراف", "adm:home")]]),
            reply_to_message_id=msg.message_id,
        )
        return

    if action == "vip_add":
        nums = _parse_ints(text, 2)
        if not nums or nums[0] <= 0 or not (-3650 <= nums[1] <= 3650) or nums[1] == 0:
            await msg.answer("⚠️ فرمت نادرست. مثال: <code>123456789 30</code>")
            return
        until = st.grant_vip(nums[0], nums[1])
        pending.pop(uid, None)
        await msg.answer(
            f"💎 VIP برای <code>{nums[0]}</code> تا <b>{_fmt_date(until)}</b> تنظیم شد.", reply_markup=back
        )
        if until > time.time() and nums[1] > 0:
            with suppress(TelegramAPIError):
                await bot.send_message(nums[0], f"🎉 اشتراک <b>VIP</b> برات فعال شد!\n⏳ مدت: {nums[1]} روز")
        return

    if action in {"vip_del", "ban", "unban", "user"}:
        nums = _parse_ints(text, 1)
        if not nums or nums[0] <= 0:
            await msg.answer("⚠️ آیدی عددی معتبر بفرست.")
            return
        target = nums[0]
        pending.pop(uid, None)
        if action == "user":
            await msg.answer(render_user(target), reply_markup=back)
        elif action == "vip_del":
            st.revoke_vip(target)
            await msg.answer(f"➖ VIP کاربر <code>{target}</code> حذف شد.", reply_markup=back)
        elif action == "ban":
            if get_deps().is_admin(target):
                await msg.answer("⛔ نمی‌شود ادمین را مسدود کرد.", reply_markup=back)
            else:
                st.set_banned(target, True)
                await msg.answer(f"🚫 کاربر <code>{target}</code> مسدود شد.", reply_markup=back)
        else:
            st.set_banned(target, False)
            await msg.answer(f"✅ مسدودی <code>{target}</code> برداشته شد.", reply_markup=back)
        return

    if action == "gencode":
        nums = _parse_ints(text, 1)
        if not nums or not (1 <= nums[0] <= 3650):
            await msg.answer("⚠️ تعداد روز (۱ تا ۳۶۵۰) را بفرست. مثال: <code>30 5</code>")
            return
        count = 1
        parts = text.split()
        if len(parts) > 1 and parts[1].isdigit():
            count = max(1, min(int(parts[1]), 50))
        codes = [st.create_code(nums[0]) for _ in range(count)]
        pending.pop(uid, None)
        body = "\n".join(f"<code>{c}</code>" for c in codes)
        await msg.answer(
            f"🎟 <b>{count}</b> کد {nums[0]} روزه ساخته شد:\n\n{body}\n\nکاربر باید <code>/redeem کد</code> بفرستد.",
            reply_markup=back,
        )
        return

    if action in {"set_free_limit", "set_vip_limit", "set_ttl"}:
        nums = _parse_ints(text, 1)
        if nums is None:
            await msg.answer("⚠️ یک عدد بفرست.")
            return
        value = nums[0]
        if action == "set_ttl":
            if not 1 <= value <= 72:
                await msg.answer("⚠️ عدد بین ۱ تا ۷۲ بفرست.")
                return
            st.set_setting("post_ttl_seconds", value * 3600)
        else:
            if value < -1 or value > 100000:
                await msg.answer("⚠️ عدد نامعتبر.")
                return
            st.set_setting("free_daily_limit" if action == "set_free_limit" else "vip_daily_limit", value)
        pending.pop(uid, None)
        body, kb = render_settings()
        await msg.answer("✅ ذخیره شد.\n\n" + body, reply_markup=kb)
        return

    pending.pop(uid, None)


@router.callback_query(F.data == "adm:bc_yes", IsAdmin())
async def cb_broadcast_go(cq: CallbackQuery, bot: Bot) -> None:
    state = pending.pop(cq.from_user.id, None)
    if not state or state.action != "broadcast_confirm":
        await cq.answer("منقضی شد. دوباره از پنل شروع کن.", show_alert=True)
        return
    await cq.answer("ارسال شروع شد")
    await _edit(cq, "📣 در حال ارسال همگانی...")
    asyncio.create_task(_broadcast(bot, cq.message.chat.id, state.payload))


async def _broadcast(bot: Bot, admin_chat: int, message_id: int) -> None:
    st = get_deps().store
    ok = fail = 0
    for uid in st.all_user_ids():
        for _ in range(3):
            try:
                await bot.copy_message(uid, admin_chat, message_id)
                ok += 1
                break
            except TelegramRetryAfter as err:
                await asyncio.sleep(err.retry_after + 1)
            except (TelegramForbiddenError, TelegramAPIError):
                fail += 1
                break
        await asyncio.sleep(0.05)
    with suppress(TelegramAPIError):
        await bot.send_message(admin_chat, f"📣 ارسال همگانی تمام شد.\n✅ موفق: <b>{ok}</b>\n❌ ناموفق: <b>{fail}</b>")
