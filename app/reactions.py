"""Auto-reaction helper: reacts to recent posts in channels when bots require it."""

from __future__ import annotations

import asyncio
import logging
import random
import re
from urllib.parse import urlparse

from telethon import TelegramClient
from telethon.errors import FloodWaitError, RPCError, ChatWriteForbiddenError
from telethon.tl.functions.messages import SendReactionRequest
from telethon.tl.types import ReactionEmoji

# Reactions that look natural and are universally supported
NATURAL_REACTIONS = ["❤️", "👍", "🔥", "😍", "👏", "🎉", "💯", "⚡", "🥰", "🤩", "😎", "💪"]

# Persian and English patterns that indicate a reaction requirement
REACTION_REQUIRED_PATTERNS = [
    r"ری\s*اکشن",           # ری اکشن
    r"react",                # react
    r"reaction",             # reaction
    r"پست\s*(آخر|اخر)",      # پست آخر/اخر
    r"روی\s*(پست|post)",     # روی پست
    r"لایک\s*کن",            # لایک کن
    r"واکنش",                # واکنش
    r"emoji.*post",
    r"send.*react",
    r"add.*react",
]


def detect_reaction_required(text: str) -> bool:
    """Return True if bot message is asking user to react to channel posts."""
    lower = text.lower()
    return any(re.search(p, lower, re.IGNORECASE) for p in REACTION_REQUIRED_PATTERNS)


def extract_channel_usernames_from_text(text: str) -> list[str]:
    """Extract channel @username or t.me/channel links from plain text."""
    tme_links = re.findall(r"https?://t\.me/([A-Za-z0-9_]{5,})", text)
    at_mentions = re.findall(r"@([A-Za-z0-9_]{5,})", text)

    seen = set()
    result = []
    for name in tme_links + at_mentions:
        low = name.lower()
        if low not in seen:
            seen.add(low)
            result.append(name)
    return result


def extract_channel_usernames_from_buttons(message: object) -> list[str]:
    """Extract channel usernames from inline URL buttons in a message."""
    result = []
    seen = set()
    buttons = getattr(message, "buttons", None) or []
    for row in buttons:
        for btn in row:
            url = getattr(btn, "url", None)
            if not url:
                continue
            parsed = urlparse(url)
            if parsed.netloc.lower() in {"t.me", "www.t.me"}:
                path = parsed.path.strip("/")
                if path and not path.startswith("+") and not path.startswith("joinchat"):
                    low = path.lower()
                    if low not in seen and re.fullmatch(r"[A-Za-z0-9_]{5,}", path):
                        seen.add(low)
                        result.append(path)
    return result


async def react_to_recent_posts(
    client: TelegramClient,
    channel_username: str,
    num_posts: int = 3,
    reactions_per_post: int = 1,
    delay: float = 1.5,
) -> int:
    """React to the most recent `num_posts` posts in a channel.
    
    Returns the number of posts successfully reacted to.
    """
    try:
        entity = await client.get_entity(channel_username)
    except Exception as e:
        logging.warning("Could not resolve channel @%s: %s", channel_username, e)
        return 0

    try:
        messages = await client.get_messages(entity, limit=num_posts)
    except Exception as e:
        logging.warning("Could not get messages from @%s: %s", channel_username, e)
        return 0

    reacted = 0
    for msg in messages:
        if not getattr(msg, "id", None):
            continue

        # Skip service messages (no text, no media)
        if not getattr(msg, "text", None) and not getattr(msg, "media", None):
            continue

        # Pick a random reaction
        emoji = random.choice(NATURAL_REACTIONS)

        for attempt in range(2):
            try:
                await client(SendReactionRequest(
                    peer=entity,
                    msg_id=msg.id,
                    reaction=[ReactionEmoji(emoticon=emoji)],
                    big=False,
                    add_to_recent=True,
                ))
                logging.info("Reacted %s to msg %s in @%s", emoji, msg.id, channel_username)
                reacted += 1
                break
            except FloodWaitError as e:
                if e.seconds > 60 or attempt == 1:
                    logging.warning("FloodWait reacting to @%s: %ss", channel_username, e.seconds)
                    break
                await asyncio.sleep(e.seconds + 1)
            except (ChatWriteForbiddenError, RPCError) as e:
                logging.warning("Could not react to @%s msg %s: %s", channel_username, msg.id, e)
                break
            except Exception as e:
                logging.warning("Unexpected error reacting to @%s: %s", channel_username, e)
                break

        if reacted > 0:
            await asyncio.sleep(delay)

    return reacted


async def auto_react_from_message(
    client: TelegramClient,
    message: object,
    num_posts: int = 3,
    progress=None,
) -> int:
    """Given a bot message that requires reactions, find channels and react.
    
    Returns total number of posts reacted to.
    """
    text = getattr(message, "raw_text", "") or ""
    channels_from_text = extract_channel_usernames_from_text(text)
    channels_from_buttons = extract_channel_usernames_from_buttons(message)

    # Merge deduped: buttons first (more reliable)
    seen: set[str] = set()
    targets: list[str] = []
    for ch in channels_from_buttons + channels_from_text:
        low = ch.lower()
        if low not in seen:
            seen.add(low)
            targets.append(ch)

    if not targets:
        logging.info("No channel targets found in message for auto-react")
        return 0

    total = 0
    for channel in targets:
        if progress:
            await progress.report(f"[❤️] Reacting to last {num_posts} post(s) in @{channel}...")

        reacted = await react_to_recent_posts(
            client=client,
            channel_username=channel,
            num_posts=num_posts,
        )
        total += reacted

        if reacted > 0 and progress:
            await progress.report(f"[✓] Reacted to {reacted} post(s) in @{channel}", in_place=True)
        elif progress:
            await progress.report(f"[⚠️] Could not react in @{channel}", in_place=True)

    return total
