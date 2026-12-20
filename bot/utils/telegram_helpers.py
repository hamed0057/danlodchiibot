"""
telegram_helpers.py
-------------------
Central utilities for safe Telegram message sending.

Key guarantee: NOTHING in this module ever raises an unhandled exception
that could crash a handler or worker. Every send function normalizes
Markdown v1 bold syntax (**text** -> *text*) and has a plain-text fallback,
so Markdown parse errors from usernames, captions, or dynamic content can
never take down the bot.
"""

import logging
import re
from typing import Optional, Union

from aiogram.types import Message, CallbackQuery
from aiogram.exceptions import TelegramBadRequest

logger = logging.getLogger(__name__)

_BOLD_RE = re.compile(r'(?<!\\)\*\*(.+?)(?<!\\)\*\*')


# ---------------------------------------------------------------------------
# ESCAPING & FORMATTING
# ---------------------------------------------------------------------------

def safe_md(text: Optional[str]) -> str:
    """Escape Telegram Markdown v1 special characters in dynamic strings."""
    if not text:
        return ""
    return (
        str(text)
        .replace('\\', '\\\\')
        .replace('_', '\\_')
        .replace('*', '\\*')
        .replace('`', '\\`')
        .replace('[', '\\[')
    )


def normalize_md_v1(text: Optional[str]) -> str:
    """Converts common **bold** syntax into Telegram Markdown v1 *bold* outside backticks."""
    if not text or '**' not in text:
        return text or ""
    parts = text.split('`')
    for idx in range(0, len(parts), 2):
        parts[idx] = _BOLD_RE.sub(r'*\1*', parts[idx])
    return '`'.join(parts)


def strip_md(text: Optional[str]) -> str:
    """Remove Markdown formatting characters so text renders safely as plain."""
    if not text:
        return ""
    for ch in ('*', '_', '`', '[', ']', '\\'):
        text = text.replace(ch, '')
    return text


def _prepare_text(text: str, parse_mode: Optional[str]) -> str:
    if parse_mode == "Markdown":
        return normalize_md_v1(text)
    return text


# ---------------------------------------------------------------------------
# OUTGOING MEDIA BRANDING (Title & Filename)
# ---------------------------------------------------------------------------

_INVALID_FILENAME_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _resolve_bot_username(bot_username: Optional[str] = None) -> str:
    if bot_username is None:
        from bot.config import settings
        bot_username = settings.BOT_USERNAME
    clean = (bot_username or "").strip().lstrip("@")
    if not clean or clean.upper() == "YOUR_BOT_USERNAME":
        return ""
    return clean


def brand_title(title: Optional[str], bot_username: Optional[str] = None, max_len: int = 128) -> str:
    """Appends ' - @bot_username' right beside an audio/media title without duplicating."""
    base = re.sub(r'\s+', ' ', str(title or "")).strip()
    uname = _resolve_bot_username(bot_username)
    if not uname:
        return base[:max_len] if max_len else base

    tag = f"@{uname}"
    if tag.lower() in base.lower():
        return base[:max_len] if max_len else base

    if not base:
        return tag

    suffix = f" - {tag}"
    if max_len and len(base) + len(suffix) > max_len:
        keep = max(1, max_len - len(suffix) - 3)
        base = base[:keep].rstrip() + "..."
    return f"{base}{suffix}"


def brand_filename(filename: Optional[str], bot_username: Optional[str] = None, max_len: int = 120) -> str:
    """Appends ' - @bot_username' right beside the original filename stem before the extension."""
    raw = str(filename or "").strip()
    if not raw:
        raw = "file"
    raw = _INVALID_FILENAME_CHARS_RE.sub("_", raw).strip(" .")
    if not raw:
        raw = "file"

    uname = _resolve_bot_username(bot_username)
    if not uname:
        return raw

    tag = f"@{uname}"
    # Preserve extension safely (only if reasonable extension length <= 10 chars)
    if "." in raw and not raw.startswith("."):
        stem, ext_part = raw.rsplit(".", 1)
        if 1 <= len(ext_part) <= 10 and " " not in ext_part:
            ext = f".{ext_part}"
        else:
            stem, ext = raw, ""
    else:
        stem, ext = raw, ""

    stem = re.sub(r'\s+', ' ', stem).strip(" -_")
    if tag.lower() in stem.lower():
        return f"{stem}{ext}"

    suffix = f" - {tag}"
    if not stem:
        return f"{tag}{ext}"

    allowed_stem = max(1, max_len - len(suffix) - len(ext))
    if len(stem) > allowed_stem:
        stem = stem[:allowed_stem].rstrip(" -_.")
    return f"{stem}{suffix}{ext}"


# ---------------------------------------------------------------------------
# SAFE CHAT ACTION
# ---------------------------------------------------------------------------

async def safe_chat_action(bot, chat_id: Union[int, str], action: str = "typing") -> None:
    """Sends a native Telegram chat action (typing, upload_video, upload_photo, etc.) safely."""
    if not bot:
        return
    try:
        await bot.send_chat_action(chat_id=chat_id, action=action)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# SAFE SEND / ANSWER / EDIT  (with automatic plain-text fallback)
# ---------------------------------------------------------------------------

async def safe_answer(
    event: Union[Message, CallbackQuery],
    text: str,
    reply_markup=None,
    parse_mode: str = "Markdown",
    disable_web_page_preview: Optional[bool] = None,
) -> Optional[Message]:
    """answer() with Markdown, falls back to plain text on parse error."""
    formatted = _prepare_text(text, parse_mode)
    kwargs = {"reply_markup": reply_markup, "parse_mode": parse_mode}
    if disable_web_page_preview is not None:
        kwargs["disable_web_page_preview"] = disable_web_page_preview
    try:
        return await event.answer(formatted, **kwargs)
    except TelegramBadRequest as e:
        err = str(e).lower()
        if "can't parse" in err or "parse" in err:
            logger.warning(f"Markdown parse error in safe_answer, retrying plain: {e}")
            try:
                kwargs["parse_mode"] = None
                return await event.answer(strip_md(text), **kwargs)
            except Exception as e2:
                logger.error(f"safe_answer plain fallback failed: {e2}")
        elif "not modified" not in err:
            logger.error(f"safe_answer TelegramBadRequest: {e}")
    except Exception as e:
        logger.error(f"safe_answer unexpected error: {e}")
    return None


async def safe_reply(
    message: Message,
    text: str,
    reply_markup=None,
    parse_mode: str = "Markdown",
    disable_web_page_preview: Optional[bool] = None,
) -> Optional[Message]:
    """reply() with Markdown, falls back to plain text on parse error."""
    formatted = _prepare_text(text, parse_mode)
    kwargs = {"reply_markup": reply_markup, "parse_mode": parse_mode}
    if disable_web_page_preview is not None:
        kwargs["disable_web_page_preview"] = disable_web_page_preview
    try:
        return await message.reply(formatted, **kwargs)
    except TelegramBadRequest as e:
        err = str(e).lower()
        if "can't parse" in err or "parse" in err:
            logger.warning(f"Markdown parse error in safe_reply, retrying plain: {e}")
            try:
                kwargs["parse_mode"] = None
                return await message.reply(strip_md(text), **kwargs)
            except Exception as e2:
                logger.error(f"safe_reply plain fallback failed: {e2}")
        else:
            logger.error(f"safe_reply TelegramBadRequest: {e}")
    except Exception as e:
        logger.error(f"safe_reply unexpected error: {e}")
    return None


async def safe_edit(
    message: Message,
    text: str,
    reply_markup=None,
    parse_mode: str = "Markdown",
    disable_web_page_preview: Optional[bool] = None,
) -> Optional[Message]:
    """edit_text() with Markdown, falls back to plain text, ignores 'not modified'."""
    formatted = _prepare_text(text, parse_mode)
    kwargs = {"reply_markup": reply_markup, "parse_mode": parse_mode}
    if disable_web_page_preview is not None:
        kwargs["disable_web_page_preview"] = disable_web_page_preview
    try:
        return await message.edit_text(formatted, **kwargs)
    except TelegramBadRequest as e:
        err = str(e).lower()
        if "can't parse" in err or "parse" in err:
            logger.warning(f"Markdown parse error in safe_edit, retrying plain: {e}")
            try:
                kwargs["parse_mode"] = None
                return await message.edit_text(strip_md(text), **kwargs)
            except TelegramBadRequest as e2:
                if "not modified" not in str(e2).lower():
                    logger.error(f"safe_edit plain fallback TelegramBadRequest: {e2}")
            except Exception as e2:
                logger.error(f"safe_edit plain fallback failed: {e2}")
        elif "not modified" in err:
            pass  # harmless
        else:
            logger.error(f"safe_edit TelegramBadRequest: {e}")
    except Exception as e:
        logger.error(f"safe_edit unexpected error: {e}")
    return None


async def safe_send(
    bot,
    chat_id: Union[int, str],
    text: str,
    reply_markup=None,
    parse_mode: str = "Markdown",
    reply_to_message_id: Optional[int] = None,
    disable_web_page_preview: Optional[bool] = None,
) -> Optional[Message]:
    """bot.send_message() with Markdown, falls back to plain text on parse error."""
    formatted = _prepare_text(text, parse_mode)
    kwargs = {"reply_markup": reply_markup, "parse_mode": parse_mode}
    if reply_to_message_id is not None:
        kwargs["reply_to_message_id"] = reply_to_message_id
    if disable_web_page_preview is not None:
        kwargs["disable_web_page_preview"] = disable_web_page_preview
    try:
        return await bot.send_message(chat_id, formatted, **kwargs)
    except TelegramBadRequest as e:
        err = str(e).lower()
        if "can't parse" in err or "parse" in err:
            logger.warning(f"Markdown parse error in safe_send to {chat_id}, retrying plain: {e}")
            try:
                kwargs["parse_mode"] = None
                return await bot.send_message(chat_id, strip_md(text), **kwargs)
            except Exception as e2:
                logger.error(f"safe_send plain fallback failed: {e2}")
        else:
            logger.error(f"safe_send TelegramBadRequest: {e}")
    except Exception as e:
        logger.error(f"safe_send unexpected error: {e}")
    return None
