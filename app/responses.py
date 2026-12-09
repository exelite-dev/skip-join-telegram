"""Helpers for deciding whether a bot message is ready to process."""

from __future__ import annotations


def is_transient_response(message: object, transient_texts: list[str] | None = None) -> bool:
    """Identify a bare wait indicator, rather than a bot's actual response."""
    if transient_texts is None:
        transient_texts = ["⏳", "⌛", "...", "please wait", "processing..."]
    text = getattr(message, "raw_text", "").strip().lower()
    has_buttons = bool(getattr(message, "buttons", None))
    is_transient = any(t in text for t in transient_texts) if transient_texts else False
    return is_transient and not getattr(message, "media", None) and not has_buttons


def is_message_blocked(message: object, blocked_words: list[str]) -> bool:
    """Check if message is a text-only message containing blocked words.
    
    Media with captions are exempt from this filter.
    """
    if getattr(message, "media", None) is not None:
        return False
    raw_text = getattr(message, "raw_text", "").lower()
    return any(word in raw_text for word in blocked_words if word)


def is_lock_message(message: object) -> bool:
    """Check if message is a force-sub lock prompt rather than actual downloaded content."""
    # If the message contains media (video, file, photo, audio), it is NOT a lock prompt
    if getattr(message, "media", None) is not None:
        return False

    text = (getattr(message, "raw_text", "") or "").lower()
    lock_indicators = [
        "عضویت اجباری",
        "کانال‌های زیر عضو شوید",
        "کانالهای زیر عضو شوید",
        "ابتدا در کانال",
        "عضو کانال",
        "قفل فایل",
        "force sub",
        "must join",
        "join our channel",
        "join the channel",
        "join channel",
        "subscribe to",
    ]
    if any(ind in text for ind in lock_indicators):
        return True

    # Check for verification buttons or invite links in buttons
    buttons = getattr(message, "buttons", None) or []
    has_join_link = False
    has_verify_btn = False

    verify_keywords = ["عضو", "بررسی", "تایید", "جوین", "check", "verify", "joined", "done", "confirm"]

    for row in buttons:
        for btn in row:
            url = getattr(btn, "url", None)
            btn_text = (getattr(btn, "text", "") or "").lower()
            if url and ("t.me/" in url):
                has_join_link = True
            elif not url and any(kw in btn_text for kw in verify_keywords):
                has_verify_btn = True

    return has_join_link or has_verify_btn
