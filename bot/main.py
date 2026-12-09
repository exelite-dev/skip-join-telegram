"""
FileVault Bot — Beautiful Telegram Bot frontend for the fuckjoin delivery system.

Architecture:
  - aiogram 3.x  : Bot API layer (user interaction, progress cards, file delivery)
  - Telethon      : MTProto layer (joins channels, talks to bots, fetches media)

Both run in the same asyncio event loop.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from contextlib import suppress
from dataclasses import dataclass, field
from html import escape

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from telethon import TelegramClient

# ── fuckjoin internals ──────────────────────────────────────────────────────
from app.__main__ import (
    DeliveryCancelledError,
    deliver,
    load_env,
)
from app.channel_tracker import ChannelTracker
from app.links import extract_bot_start_links_with_labels, parse_start_link
from app.settings import (
    parse_csv_list,
    parse_int_setting,
    parse_proxy,
    parse_retry_delay,
)
from bot.admin import router as admin_router
from bot.channel import ChannelVault, channel_message_link, parse_channel_id
from bot.context import Deps, get_deps, parse_admin_ids, set_deps
from bot.progress import BotProgressReporter
from bot.sender import send_messages_to_user
from bot.store import Store, format_remaining
from bot.texts import (
    ALREADY_RUNNING,
    HELP,
    INVALID_LINK,
    NO_TASK,
    QUEUE_FULL,
    QUOTA_EXCEEDED,
    WELCOME,
)

# ─────────────────────────────────────────────────────────────────────────────
# Constants
# ─────────────────────────────────────────────────────────────────────────────

MAX_QUEUE = 50
MAX_CONCURRENT_PER_USER = 1   # Only 1 active task per user at a time

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────────────────────
# Task dataclass
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class BotTask:
    task_id: str
    user_id: int
    chat_id: int
    link: str
    progress: BotProgressReporter
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    mode: str = "fast"
    quota_charged: bool = False


# ─────────────────────────────────────────────────────────────────────────────
# State
# ─────────────────────────────────────────────────────────────────────────────

active_tasks: dict[int, BotTask] = {}   # user_id → task
# Items are (priority, sequence, task): VIP = 0 goes first, FIFO inside a priority.
task_queue: asyncio.PriorityQueue[tuple[int, int, BotTask]] = asyncio.PriorityQueue(maxsize=MAX_QUEUE)
_seq = 0
last_link: dict[int, str] = {}           # user_id → last submitted link (for /retry)

# Shared Telethon client (injected at startup)
_userbot: TelegramClient | None = None
_tracker: ChannelTracker | None = None

# Settings (injected at startup)
_retry_delay: float = 2.0
_pacing_delay: float = 3.0
_transient_texts: list[str] = []
_blocked_words: list[str] = []
_num_reaction_posts: int = 3


# ─────────────────────────────────────────────────────────────────────────────
# Router + access middleware
# ─────────────────────────────────────────────────────────────────────────────

router = Router()


def _is_member_status(member: object) -> bool:
    """Return True if a ChatMember object represents an active channel member."""
    status = getattr(member, "status", None)
    if status in ("creator", "administrator", "member"):
        return True
    if status == "restricted":
        return bool(getattr(member, "is_member", False))
    return False


async def _check_force_join(bot: Bot, user_id: int) -> bool:
    """Check whether user_id is currently a member of the force-join channel."""
    d = get_deps()
    if d.force_join_channel is None:
        return True
    try:
        member = await bot.get_chat_member(d.force_join_channel, user_id)
        return _is_member_status(member)
    except TelegramAPIError as exc:
        logger.warning("Force-join check failed for %s in %s: %s", user_id, d.force_join_channel, exc)
        return True


def _force_join_card() -> tuple[str, InlineKeyboardMarkup]:
    d = get_deps()
    ch_label = str(d.force_join_channel or "")
    url = d.force_join_url or (
        f"https://t.me/{ch_label.lstrip('@')}" if ch_label.startswith("@") else None
    )
    text = (
        "🔒 <b>عضویت اجباری</b>\n\n"
        "برای استفاده از ربات، ابتدا در کانال زیر عضو شو و بعد روی دکمه <b>«✅ عضو شدم / بررسی»</b> بزن:\n\n"
        f"📢 {escape(ch_label)}"
    )
    rows: list[list[InlineKeyboardButton]] = []
    if url:
        rows.append([InlineKeyboardButton(text="📢 عضویت در کانال", url=url)])
    rows.append([InlineKeyboardButton(text="✅ عضو شدم / بررسی", callback_data="fjoin:check")])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


class AccessMiddleware(BaseMiddleware):
    """Registers users, blocks banned users, enforces maintenance mode and force-join."""

    async def __call__(self, handler, event, data):
        user = getattr(event, "from_user", None)
        if user is None or user.is_bot:
            return await handler(event, data)
        d = get_deps()
        d.store.touch_user(user.id, user.full_name, user.username)
        if d.is_admin(user.id):
            return await handler(event, data)

        reply = None
        if d.store.is_banned(user.id):
            reply = "⛔ دسترسی تو به این ربات مسدود شده."
        elif d.store.setting("maintenance"):
            reply = "🛠 ربات موقتاً در حال بروزرسانیه. کمی بعد برگرد."
        if reply is not None:
            if isinstance(event, CallbackQuery):
                with suppress(Exception):
                    await event.answer(reply, show_alert=True)
            elif isinstance(event, Message):
                with suppress(Exception):
                    await event.answer(reply)
            return None

        # Force-join check (let fjoin:check callback pass through to its handler)
        if d.force_join_channel is not None and not (
            isinstance(event, CallbackQuery) and event.data == "fjoin:check"
        ):
            bot = data.get("bot") or getattr(event, "bot", None)
            if bot is not None and not await _check_force_join(bot, user.id):
                text, kb = _force_join_card()
                if isinstance(event, CallbackQuery):
                    with suppress(Exception):
                        await event.answer("❌ اول باید در کانال عضو بشی!", show_alert=True)
                    if event.message:
                        with suppress(Exception):
                            await event.message.answer(text, parse_mode="HTML", reply_markup=kb)
                elif isinstance(event, Message):
                    with suppress(Exception):
                        await event.answer(text, parse_mode="HTML", reply_markup=kb)
                return None

        return await handler(event, data)


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _main_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="📖 راهنما", callback_data="help"),
            InlineKeyboardButton(text="📊 وضعیت صف", callback_data="status"),
        ],
    ])


async def _send_progress_card(bot: Bot, chat_id: int, text: str) -> Message:
    return await bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML")


# ─────────────────────────────────────────────────────────────────────────────
# Handlers
# ─────────────────────────────────────────────────────────────────────────────

@router.message(CommandStart())
async def cmd_start(msg: Message) -> None:
    await msg.answer(WELCOME, parse_mode="HTML", reply_markup=_main_menu_kb())


@router.message(Command("help"))
async def cmd_help(msg: Message) -> None:
    await msg.answer(HELP, parse_mode="HTML")


@router.message(Command("status"))
async def cmd_status(msg: Message) -> None:
    q = task_queue.qsize()
    active = len(active_tasks)
    user_active = msg.from_user.id in active_tasks

    lines = [
        "📊 <b>وضعیت سیستم</b>",
        "",
        f"🔄 <b>درخواست‌های فعال:</b> {active}",
        f"📋 <b>درخواست‌های در صف:</b> {q}/{MAX_QUEUE}",
        "",
    ]
    if user_active:
        lines.append("⏳ <b>وضعیت تو:</b> درخواستت در حال پردازش است")
        lines.append("")
        lines.append("برای لغو: /cancel")
    else:
        lines.append("✅ <b>وضعیت تو:</b> آزاد — لینک بفرست تا پردازش کنم")

    await msg.answer("\n".join(lines), parse_mode="HTML")


@router.message(Command("cancel"))
async def cmd_cancel(msg: Message) -> None:
    user_id = msg.from_user.id
    task = active_tasks.get(user_id)
    if not task:
        await msg.answer(NO_TASK)
        return
    task.cancel_event.set()
    await msg.answer("⊘ <b>درخواست لغو ارسال شد...</b>", parse_mode="HTML")


@router.message(Command("retry"))
async def cmd_retry(msg: Message, bot: Bot) -> None:
    """Re-submit the last link this user sent."""
    user_id = msg.from_user.id
    if user_id in active_tasks:
        await msg.answer(ALREADY_RUNNING, parse_mode="HTML")
        return
    link = last_link.get(user_id)
    if not link:
        await msg.answer(
            "⚠️ هیچ لینک قبلی‌ای پیدا نشد.\nیه لینک جدید بفرست.",
            parse_mode="HTML",
        )
        return
    await msg.answer(f"🔁 <b>Retry:</b> <code>{escape(link)}</code>", parse_mode="HTML")
    await _enqueue(bot, msg, link, user_id)


@router.message(Command("last"))
async def cmd_last(msg: Message) -> None:
    """Show the last submitted link."""
    user_id = msg.from_user.id
    link = last_link.get(user_id)
    if link:
        await msg.answer(f"🔗 <b>آخرین لینک:</b>\n<code>{escape(link)}</code>", parse_mode="HTML")
    else:
        await msg.answer("⚠️ هیچ لینک قبلی‌ای وجود نداره.", parse_mode="HTML")


@router.callback_query(F.data == "fjoin:check")
async def cb_force_join_check(cq: CallbackQuery, bot: Bot) -> None:
    if not await _check_force_join(bot, cq.from_user.id):
        await cq.answer("❌ هنوز در کانال عضو نشدی! اول عضو شو بعد دوباره بزن.", show_alert=True)
        return
    await cq.answer("✅ عضویت تأیید شد! خوش اومدی")
    with suppress(Exception):
        await cq.message.edit_text(WELCOME, parse_mode="HTML", reply_markup=_main_menu_kb())


@router.callback_query(F.data == "help")
async def cb_help(cq) -> None:
    await cq.message.answer(HELP, parse_mode="HTML")
    await cq.answer()


@router.callback_query(F.data == "status")
async def cb_status(cq) -> None:
    q = task_queue.qsize()
    active = len(active_tasks)
    await cq.answer(f"🔄 فعال: {active} | 📋 صف: {q}/{MAX_QUEUE}", show_alert=True)


@router.message(Command("mode"))
async def cmd_mode(msg: Message) -> None:
    text, kb = _mode_card(msg.from_user.id)
    await msg.answer(text, reply_markup=kb)


def _mode_card(uid: int) -> tuple[str, InlineKeyboardMarkup]:
    d = get_deps()
    current = d.store.user_mode(uid)
    channel_ok = bool(d.vault and d.vault.ready)
    text = (
        "🚀 <b>روش ارسال فایل</b>\n\n"
        "⚡️ <b>سریع (کانال):</b> فایل داخل کانال گذاشته می‌شه، خودت ذخیره/دانلودش می‌کنی و بعد می‌تونی حذفش کنی. "
        "فوری و بدون محدودیت حجم است."
        f"{'' if channel_ok else ' <i>(فعلاً کانال آماده نیست)</i>'}\n\n"
        "🐢 <b>مستقیم (کند):</b> فایل از مسیر تلگرام بدون ذخیره روی سرور مستقیم به چت تو منتقل می‌شه. "
        "کندتره و تا ۵۰ مگابایت.\n\n"
        f"روش فعلی: <b>{'⚡️ سریع' if current == 'fast' else '🐢 مستقیم'}</b>"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=("✅ " if current == "fast" else "") + "⚡️ سریع", callback_data="mode:fast"),
        InlineKeyboardButton(text=("✅ " if current == "slow" else "") + "🐢 مستقیم", callback_data="mode:slow"),
    ]])
    return text, kb


@router.callback_query(F.data.in_({"mode:fast", "mode:slow"}))
async def cb_mode(cq: CallbackQuery) -> None:
    get_deps().store.set_user_mode(cq.from_user.id, cq.data.split(":", 1)[1])
    text, kb = _mode_card(cq.from_user.id)
    with suppress(Exception):
        await cq.message.edit_text(text, reply_markup=kb)
    await cq.answer("ذخیره شد ✅")


@router.message(Command("vip"))
async def cmd_vip(msg: Message) -> None:
    d = get_deps()
    uid = msg.from_user.id
    st = d.store
    free_l, vip_l = st.setting("free_daily_limit"), st.setting("vip_daily_limit")
    fmt = lambda n: "نامحدود" if int(n) < 0 else str(n)  # noqa: E731
    if st.is_vip(uid):
        status = f"💎 <b>VIP فعال است</b>\n⏳ باقی‌مانده: <b>{format_remaining(st.vip_remaining(uid))}</b>"
    else:
        status = "👤 اشتراک VIP نداری."
    await msg.answer(
        f"{status}\n\n"
        "━━━━━━━━━━━━━━━\n"
        "<b>مزایای VIP 💎</b>\n"
        f"• سقف روزانه: <b>{fmt(vip_l)}</b> درخواست (عادی: {fmt(free_l)})\n"
        "• 🚀 اولویت در صف پردازش\n"
        "• 📩 هر روز سهمیه‌ی بیشتر برای فایل‌های بزرگ و ارسال سریع\n"
        "━━━━━━━━━━━━━━━\n\n"
        "برای تهیه VIP به ادمین پیام بده، بعد کد رو بفرست:\n"
        "<code>/redeem VIP-XXXXXXXX</code>"
    )


@router.message(Command("redeem"))
async def cmd_redeem(msg: Message) -> None:
    parts = (msg.text or "").split(maxsplit=1)
    if len(parts) < 2:
        await msg.answer("استفاده: <code>/redeem VIP-XXXXXXXX</code>")
        return
    days = get_deps().store.redeem_code(msg.from_user.id, parts[1])
    if days is None:
        await msg.answer("❌ کد نامعتبر است یا قبلاً استفاده شده.")
        return
    left = format_remaining(get_deps().store.vip_remaining(msg.from_user.id))
    await msg.answer(f"🎉 <b>VIP فعال شد!</b>\n+{days} روز — باقی‌مانده: <b>{left}</b>")


@router.callback_query(F.data.startswith("post:"))
async def cb_post(cq: CallbackQuery, bot: Bot) -> None:
    d = get_deps()
    try:
        _, action, post_id = cq.data.split(":", 2)
    except ValueError:
        await cq.answer("نامعتبر", show_alert=True)
        return
    post = d.store.get_post(post_id)
    if not post:
        await cq.answer("این پست دیگر وجود ندارد (احتمالاً حذف شده).", show_alert=True)
        with suppress(Exception):
            await cq.message.edit_reply_markup(reply_markup=None)
        return
    if post["owner"] != cq.from_user.id and not d.is_admin(cq.from_user.id):
        await cq.answer("این پست مال تو نیست.", show_alert=True)
        return
    vault = d.vault
    if vault is None:
        await cq.answer("کانال تنظیم نشده.", show_alert=True)
        return

    if action == "del":
        if await vault.delete_post(post_id):
            await cq.answer("🗑 حذف شد")
            with suppress(Exception):
                await cq.message.edit_text("🗑 <b>فایل‌ها از کانال حذف شدند.</b>\n\nلینک بعدی رو بفرست 👇")
        else:
            await cq.answer("حذف ناموفق بود. بعداً دوباره تلاش کن (یا خودکار حذف می‌شود).", show_alert=True)
    elif action == "keep":
        d.store.mark_kept(post_id)
        left = format_remaining(max(0.0, post["created"] + float(d.store.setting("post_ttl_seconds")) - time.time()))
        await cq.answer("📌 باشه، نگه می‌دارم")
        with suppress(Exception):
            await cq.message.edit_reply_markup(reply_markup=_keep_kb(cq.message, post_id))
            await cq.message.answer(f"📌 فایل‌ها تا <b>{left}</b> دیگر در کانال می‌مانند، بعد خودکار حذف می‌شوند.")
    elif action == "get":
        await cq.answer("در حال ارسال...")
        try:
            await bot.copy_messages(cq.message.chat.id, vault.channel_id, post["ids"])
        except Exception as exc:  # noqa: BLE001
            logger.warning("copy_messages failed: %s", exc)
            await cq.message.answer("⚠️ ارسال به چت ممکن نشد؛ از داخل کانال دانلود کن.")
    else:
        await cq.answer("نامعتبر", show_alert=True)


def _keep_kb(message: Message, post_id: str) -> InlineKeyboardMarkup:
    """Same keyboard minus the 'keep' button."""
    rows = []
    for row in (message.reply_markup.inline_keyboard if message.reply_markup else []):
        kept = [b for b in row if b.callback_data != f"post:keep:{post_id}"]
        if kept:
            rows.append(kept)
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.message(F.text)
async def handle_link(msg: Message, bot: Bot) -> None:
    user_id = msg.from_user.id
    text = (msg.text or "").strip()

    # Try parsing as a full start link
    link = None
    try:
        parsed = parse_start_link(text)
        link = parsed.url
    except ValueError:
        pass

    if not link:
        # Try extracting from raw message entities/text
        bot_links = extract_bot_start_links_with_labels(msg)
        if bot_links:
            link = bot_links[0].url

    if not link:
        await msg.answer(INVALID_LINK, parse_mode="HTML")
        return

    # Check if user already has an active task
    if user_id in active_tasks:
        await msg.answer(ALREADY_RUNNING, parse_mode="HTML")
        return

    await _enqueue(bot, msg, link, user_id)


async def _enqueue(bot: Bot, msg: Message, link: str, user_id: int) -> None:
    """Quota-check, create a progress card, build a BotTask, and push it to the queue."""
    d = get_deps()
    quota = d.store.quota_status(user_id)
    if not quota.allowed:
        await msg.answer(
            QUOTA_EXCEEDED.format(limit=quota.limit)
            + ("" if d.store.is_vip(user_id) else "\n\n💎 با <b>VIP</b> سقف بالاتر و اولویت صف می‌گیری: /vip"),
            parse_mode="HTML",
        )
        return

    last_link[user_id] = link  # Remember for /retry
    mode = d.store.user_mode(user_id)
    vip = d.store.is_vip(user_id)

    card = await msg.answer(
        "<b>⏳ در حال پردازش...</b>\n<pre>[★] در صف قرار گرفت</pre>\n\n"
        f"🚀 روش: <b>{'سریع (کانال)' if mode == 'fast' else 'مستقیم (کند)'}</b>"
        f"{'  💎 اولویت VIP' if vip else ''}\n"
        "💡 <i>برای لغو <code>/cancel</code> بفرست — برای retry: <code>/retry</code></i>",
        parse_mode="HTML",
    )

    progress = BotProgressReporter(
        bot=bot,
        chat_id=msg.chat.id,
        message_id=card.message_id,
        task_id=str(uuid.uuid4())[:8],
    )

    task = BotTask(
        task_id=progress.task_id,
        user_id=user_id,
        chat_id=msg.chat.id,
        link=link,
        progress=progress,
        mode=mode,
    )

    global _seq
    _seq += 1
    try:
        task_queue.put_nowait((0 if vip else 1, _seq, task))
    except asyncio.QueueFull:
        await progress.report(QUEUE_FULL, failed=True, sent_count=0)
        return

    d.store.consume_quota(user_id)
    task.quota_charged = True
    active_tasks[user_id] = task


# ─────────────────────────────────────────────────────────────────────────────
# Worker
# ─────────────────────────────────────────────────────────────────────────────

async def worker(bot: Bot) -> None:
    """Sequential task worker — one delivery at a time, VIP first."""
    while True:
        _prio, _n, task = await task_queue.get()
        success = False
        try:
            success = await _process_task(bot, task)
        except Exception as exc:
            logger.exception("Unexpected worker error for task %s", task.task_id)
            with suppress(Exception):
                await task.progress.report(
                    f"[✗] خطای غیرمنتظره: {exc.__class__.__name__}",
                    failed=True,
                    sent_count=0,
                )
        finally:
            active_tasks.pop(task.user_id, None)
            task_queue.task_done()
            with suppress(Exception):
                store = get_deps().store
                if not success and task.quota_charged:
                    store.refund_quota(task.user_id)
                if not task.cancel_event.is_set():
                    store.record_outcome(success)


def _result_kb(post_id: str, link: str | None, invite: str | None) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if invite:
        rows.append([InlineKeyboardButton(text="➕ عضویت در کانال", url=invite)])
    if link:
        rows.append([InlineKeyboardButton(text="📥 باز کردن فایل در کانال", url=link)])
    rows.append([InlineKeyboardButton(text="📩 دریافت در همین چت", callback_data=f"post:get:{post_id}")])
    rows.append([
        InlineKeyboardButton(text="🗑 حذف از کانال", callback_data=f"post:del:{post_id}"),
        InlineKeyboardButton(text="📌 نگه دار", callback_data=f"post:keep:{post_id}"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _deliver_via_channel(bot: Bot, task: BotTask, messages: list[object], status: str) -> bool:
    """Fast mode: copy to the vault channel server-side, hand the user links + delete buttons."""
    d = get_deps()
    vault = d.vault
    assert vault is not None
    await task.progress.report("[🚀] در حال ارسال به کانال...")
    ids = await vault.post(messages)
    if not ids:
        await task.progress.report("[✗] هیچ پیامی به کانال ارسال نشد.", failed=True, sent_count=0)
        return False

    post_id = d.store.add_post(task.user_id, ids)
    link = channel_message_link(vault.channel_id, ids[0])
    invite = await vault.invite_link()
    ttl_h = int(d.store.setting("post_ttl_seconds")) // 3600
    await task.progress.report(status, success=True, sent_count=len(ids))
    await bot.send_message(
        chat_id=task.chat_id,
        text=(
            f"🎉 <b>آماده شد!</b>  ({len(ids)} پیام)\n\n"
            "فایل‌ها داخل کانال قرار گرفتن؛ از اونجا <b>ذخیره</b> یا <b>دانلود</b> کن.\n"
            "بعدش بگو حذف کنم یا بمونه.\n\n"
            f"⏱ همه پست‌ها بعد از <b>{ttl_h} ساعت</b> خودکار حذف می‌شن."
        ),
        reply_markup=_result_kb(post_id, link, invite),
    )
    return True


async def _deliver_direct(bot: Bot, task: BotTask, messages: list[object], status: str) -> bool:
    """Slow mode: stream through Telethon, no disk. Oversize files fall back to the channel."""
    d = get_deps()
    await task.progress.report("[📤] در حال ارسال مستقیم به شما...")
    report = await send_messages_to_user(
        bot=bot,
        client=_userbot,
        chat_id=task.chat_id,
        messages=messages,
        progress=task.progress,
        cancel_check=task.cancel_event.is_set,
    )

    channel_ok = False
    if report.too_large:
        if d.vault and d.vault.ready:
            await task.progress.report(
                f"[ℹ️] {len(report.too_large)} فایل بزرگ‌تر از ۵۰ مگابایت است؛ از طریق کانال ارسال می‌شود."
            )
            channel_ok = await _deliver_via_channel(bot, task, report.too_large, status)
        else:
            await bot.send_message(
                task.chat_id,
                f"⚠️ {len(report.too_large)} فایل بزرگ‌تر از ۵۰ مگابایت است و روش مستقیم نمی‌تواند بفرستد.\n"
                "ادمین باید کانال را تنظیم کند تا این فایل‌ها با روش سریع ارسال شوند.",
            )

    if report.sent:
        if not channel_ok:
            await task.progress.report(status, success=True, sent_count=report.sent)
        await bot.send_message(
            chat_id=task.chat_id,
            text=(
                f"🎉 <b>تحویل موفق!</b>\n\n📦 <b>{report.sent}</b> فایل ارسال شد.\n\n"
                "<i>می‌تونی لینک بعدی رو بفرستی 👇</i>"
            ),
        )
        return True
    if channel_ok:
        return True
    await task.progress.report(
        "[✗] فایل‌ها دریافت شدن ولی ارسال ناموفق بود (احتمالاً محافظت‌شده هستند).",
        failed=True,
        sent_count=0,
    )
    return False


async def _process_task(bot: Bot, task: BotTask) -> bool:
    """Run one delivery end-to-end. Returns True on success."""
    progress = task.progress
    d = get_deps()

    if task.cancel_event.is_set():
        await progress.report("[⊘] لغو شد قبل از شروع.", cancelled=True, sent_count=0)
        return False

    await progress.report("[★] شروع پردازش...")

    try:
        status, delivered_messages = await deliver(
            client=_userbot,
            command=task.link,
            retry_delay_seconds=_retry_delay,
            progress=progress,
            recipient="me",          # Staged in Saved Messages
            tracker=_tracker,
            pacing_delay=_pacing_delay,
            transient_texts=_transient_texts,
            blocked_words=_blocked_words,
            cancel_event=task.cancel_event,
            num_reaction_posts=_num_reaction_posts,
        )

        if task.cancel_event.is_set():
            await progress.report("[⊘] لغو شد.", cancelled=True, sent_count=0)
            return False

        if not delivered_messages:
            await progress.report(status, failed=True, sent_count=0)
            return False

        use_channel = task.mode == "fast" and d.vault is not None and d.vault.ready
        if task.mode == "fast" and not use_channel:
            await progress.report("[ℹ️] کانال آماده نیست؛ به روش مستقیم ارسال می‌شود.")

        if use_channel:
            try:
                return await _deliver_via_channel(bot, task, delivered_messages, status)
            except Exception:
                logger.exception("Channel delivery failed; falling back to direct stream")
                await progress.report("[⚠️] ارسال به کانال خطا داد؛ تلاش با روش مستقیم...")
        return await _deliver_direct(bot, task, delivered_messages, status)

    except DeliveryCancelledError:
        await progress.report("[⊘] پردازش لغو شد.", cancelled=True, sent_count=0)
    except (TimeoutError, asyncio.TimeoutError):
        await progress.report(
            "[✗] ربات مقصد جواب نداد (timeout).\n\n"
            "احتمالات:\n"
            "• لینک منقضی شده → یه لینک تازه بگیر\n"
            "• ربات این اکانت رو block کرده\n"
            "• ربات موقتاً آفلاینه\n\n"
            "برای تلاش مجدد با همین لینک: /retry",
            failed=True,
            sent_count=0,
        )
    except Exception as exc:
        logger.exception("Delivery error for task %s", task.task_id)
        await progress.report(
            f"[✗] خطا: {exc.__class__.__name__}: {escape(str(exc)[:200])}",
            failed=True,
            sent_count=0,
        )
    return False


# ─────────────────────────────────────────────────────────────────────────────
# Startup
# ─────────────────────────────────────────────────────────────────────────────

async def set_bot_commands(bot: Bot) -> None:
    await bot.set_my_commands([
        BotCommand(command="start",  description="شروع / صفحه اصلی"),
        BotCommand(command="help",   description="راهنمای استفاده"),
        BotCommand(command="status", description="وضعیت صف پردازش"),
        BotCommand(command="retry",  description="تلاش مجدد با آخرین لینک"),
        BotCommand(command="last",   description="نمایش آخرین لینک ارسالی"),
        BotCommand(command="cancel", description="لغو درخواست فعلی"),
        BotCommand(command="mode",   description="انتخاب روش ارسال (سریع/مستقیم)"),
        BotCommand(command="vip",    description="وضعیت و مزایای VIP"),
        BotCommand(command="redeem", description="فعال‌سازی کد VIP"),
    ])


async def main() -> None:
    global _userbot, _tracker
    global _retry_delay, _pacing_delay, _transient_texts, _blocked_words, _num_reaction_posts

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    logging.getLogger("telethon").setLevel(logging.WARNING)
    logging.getLogger("aiogram").setLevel(logging.WARNING)

    load_env()

    # ── Load settings ──────────────────────────────────────────────────────
    bot_token = os.environ.get("BOT_TOKEN") or os.environ.get("TELEGRAM_BOT_TOKEN")
    if not bot_token:
        raise RuntimeError("BOT_TOKEN not set in .env")

    api_id    = int(os.environ["API_ID"])
    api_hash  = os.environ["API_HASH"]

    _retry_delay       = parse_retry_delay(os.environ.get("RETRY_DELAY_SECONDS"))
    _pacing_delay      = float(os.environ.get("JOIN_PACING_DELAY_SECONDS", "3"))
    _num_reaction_posts = parse_int_setting(os.environ.get("REACTION_POST_COUNT"), default=3)

    default_transients = ["...", "please wait", "processing...", "⏳", "⌛"]
    _transient_texts   = parse_csv_list(os.environ.get("TRANSIENT_TEXTS"), default=default_transients)
    _blocked_words     = parse_csv_list(os.environ.get("BLOCKED_TEXT_WORDS"), default=[])

    proxy = parse_proxy(os.environ.get("TG_PROXY"))

    # ── Start Telethon userbot ─────────────────────────────────────────────
    _userbot = TelegramClient(
        os.environ.get("SESSION_NAME", "sessions/fuckjoin"),
        api_id,
        api_hash,
        flood_sleep_threshold=0,
        proxy=proxy,
    )
    _tracker = ChannelTracker()

    await _userbot.start()
    me = await _userbot.get_me()
    logger.info("Userbot logged in as: %s (@%s) [ID: %s]", me.first_name, me.username, me.id)

    max_channels = parse_int_setting(os.environ.get("MAX_JOINED_CHANNELS"), default=100)
    cleanup_loop = asyncio.create_task(
        _tracker.run_cleanup_loop(client=_userbot, max_channels=max_channels)
    )

    # ── Start aiogram bot ──────────────────────────────────────────────────
    bot = Bot(token=bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp  = Dispatcher()

    store = Store(os.environ.get("BOT_STATE_PATH", "data/bot_state.json"))
    admins = parse_admin_ids(os.environ.get("ADMINS"))
    dependencies = Deps(store=store, admins=admins, userbot=_userbot)
    set_deps(dependencies)
    if not admins:
        logger.warning("ADMINS is empty — nobody can open /admin")

    vault_task: asyncio.Task | None = None
    channel_id = parse_channel_id(os.environ.get("CHANNEL_ID"))
    if channel_id is not None:
        dependencies.vault = ChannelVault(
            bot, _userbot, channel_id, store,
            invite_link=os.environ.get("CHANNEL_INVITE_LINK"),
        )
        dependencies.vault_status = await dependencies.vault.check()
        if dependencies.vault.ready:
            logger.info("Vault channel ready: %s", channel_id)
        else:
            logger.warning("Vault channel NOT ready: %s", dependencies.vault_status)
        vault_task = asyncio.create_task(dependencies.vault.cleanup_loop())
    else:
        logger.warning("CHANNEL_ID not set — fast (channel) mode disabled, using slow mode only")

    force_ch = parse_channel_id(os.environ.get("FORCE_JOIN_CHANNEL"))
    if force_ch is not None:
        dependencies.force_join_channel = force_ch
        dependencies.force_join_url = os.environ.get("FORCE_JOIN_URL") or (
            f"https://t.me/{force_ch.lstrip('@')}" if isinstance(force_ch, str) else None
        )
        logger.info("Force-join channel enabled: %s", force_ch)

    dp.message.outer_middleware(AccessMiddleware())
    dp.callback_query.outer_middleware(AccessMiddleware())
    dp.include_router(admin_router)
    dp.include_router(router)

    await set_bot_commands(bot)
    bot_info = await bot.get_me()
    logger.info("Bot started: @%s", bot_info.username)
    logger.info("🚀 FileVault Bot is live! Send a link to @%s", bot_info.username)

    # ── Worker task ───────────────────────────────────────────────────────
    worker_task = asyncio.create_task(worker(bot))

    try:
        await dp.start_polling(bot, allowed_updates=["message", "callback_query"])
    finally:
        background = [worker_task, cleanup_loop] + ([vault_task] if vault_task else [])
        for t in background:
            t.cancel()
        for t in background:
            with suppress(asyncio.CancelledError):
                await t
        await bot.session.close()
        await _userbot.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
