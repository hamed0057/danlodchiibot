import json
import logging
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import aiohttp
from aiogram import Bot
from aiogram.types import (
    FSInputFile, InputMediaDocument, InputMediaPhoto, InputMediaVideo,
)

from bot.config import BASE_DIR, settings
from bot.database import crud
from bot.database.models import ArchivedMedia
from bot.database.session import get_db_session
from bot.utils.telegram_helpers import brand_title, brand_filename

logger = logging.getLogger(__name__)

# SystemSetting keys (configured right from /admin inside Telegram!)
KEY_ENABLED = "archive_enabled"
KEY_INCLUDE_STORIES = "archive_include_stories"
KEY_PRIMARY_ID = "archive_primary_channel_id"
KEY_PRIMARY_TITLE = "archive_primary_channel_title"
KEY_BACKUP_ID = "archive_backup_channel_id"
KEY_BACKUP_TITLE = "archive_backup_channel_title"

KEY_API_ID = "telegram_api_id"
KEY_API_HASH = "telegram_api_hash"
KEY_LOCAL_API_URL = "local_bot_api_url"
KEY_AUTO_COMPRESS = "auto_compress_50mb"

_ENV_SYNC_ALLOWLIST = {"TELEGRAM_API_ID", "TELEGRAM_API_HASH", "LOCAL_BOT_API_URL"}

# Lightweight in-memory circuit breaker so dead/unreachable archive channels never stall downloads
_channel_cooldowns: Dict[int, float] = {}
_channel_fail_counts: Dict[int, int] = {}

_PERMANENT_CHANNEL_ERRORS = (
    "chat not found",
    "bot was kicked",
    "bot is not a member",
    "forbidden",
    "not enough rights",
    "need administrator rights",
    "have no rights to send",
    "channel_private",
    "deactivated",
    "peer_id_invalid",
    "chat_write_forbidden",
)


def is_channel_in_cooldown(channel_id: Optional[int]) -> bool:
    if not channel_id:
        return False
    until = _channel_cooldowns.get(channel_id, 0.0)
    if until <= time.time():
        _channel_cooldowns.pop(channel_id, None)
        return False
    return True


def record_channel_success(channel_id: Optional[int]) -> None:
    if not channel_id:
        return
    _channel_cooldowns.pop(channel_id, None)
    _channel_fail_counts.pop(channel_id, None)


def record_channel_failure(channel_id: Optional[int], err: Exception | str) -> None:
    if not channel_id:
        return
    err_low = str(err).lower()
    if any(k in err_low for k in _PERMANENT_CHANNEL_ERRORS):
        _channel_cooldowns[channel_id] = time.time() + 1800  # 30 min cooldown
        _channel_fail_counts[channel_id] = 0
        logger.warning(f"Archive channel {channel_id} unreachable (30m cooldown): {str(err)[:120]}")
        return
    if "retry after" in err_low or "flood" in err_low:
        m = re.search(r"(\d+)", err_low)
        wait_sec = min(1800, max(60, int(m.group(1)) + 15)) if m else 300
        _channel_cooldowns[channel_id] = time.time() + wait_sec
        logger.warning(f"Archive channel {channel_id} rate-limited ({wait_sec}s cooldown).")
        return
    cnt = _channel_fail_counts.get(channel_id, 0) + 1
    _channel_fail_counts[channel_id] = cnt
    if cnt >= 2:
        _channel_cooldowns[channel_id] = time.time() + 300  # 5 min cooldown
        _channel_fail_counts[channel_id] = 0
        logger.warning(f"Archive channel {channel_id} failed {cnt} times (5m cooldown): {str(err)[:120]}")


def _parse_int(val: Any) -> Optional[int]:
    if val is None or val == "":
        return None
    try:
        return int(str(val).strip())
    except (ValueError, TypeError):
        return None


def _to_bool(val: Any, default: bool = False) -> bool:
    if val is None:
        return default
    return str(val).strip().lower() in ("true", "1", "yes", "on")


async def get_archive_config() -> Dict[str, Any]:
    async with get_db_session() as session:
        enabled = _to_bool(await crud.get_system_setting(session, KEY_ENABLED, "true"), default=True)
        include_stories = _to_bool(await crud.get_system_setting(session, KEY_INCLUDE_STORIES, "false"), default=False)
        primary_id = _parse_int(await crud.get_system_setting(session, KEY_PRIMARY_ID, None))
        primary_title = await crud.get_system_setting(session, KEY_PRIMARY_TITLE, "")
        backup_id = _parse_int(await crud.get_system_setting(session, KEY_BACKUP_ID, None))
        backup_title = await crud.get_system_setting(session, KEY_BACKUP_TITLE, "")
    return {
        "enabled": enabled,
        "include_stories": include_stories,
        "primary_id": primary_id,
        "primary_title": str(primary_title or ""),
        "backup_id": backup_id,
        "backup_title": str(backup_title or ""),
    }


async def set_archive_channel(slot: str, chat_id: Optional[int], title: str = "") -> None:
    """slot is 'primary' or 'backup'. Pass chat_id=None to clear."""
    id_key = KEY_PRIMARY_ID if slot == "primary" else KEY_BACKUP_ID
    title_key = KEY_PRIMARY_TITLE if slot == "primary" else KEY_BACKUP_TITLE
    if chat_id is not None:
        record_channel_success(chat_id)
    async with get_db_session() as session:
        await crud.set_system_setting(session, id_key, "" if chat_id is None else str(chat_id))
        await crud.set_system_setting(session, title_key, title or "")


async def toggle_archive_setting(key: str, default: bool = False) -> bool:
    async with get_db_session() as session:
        curr = _to_bool(await crud.get_system_setting(session, key, "true" if default else "false"), default=default)
        new_val = not curr
        await crud.set_system_setting(session, key, "true" if new_val else "false")
        return new_val


def should_archive_content(cfg: Dict[str, Any], content_type: str) -> bool:
    if not cfg.get("enabled"):
        return False
    if not cfg.get("primary_id") and not cfg.get("backup_id"):
        return False
    if content_type in ("story", "highlight") and not cfg.get("include_stories"):
        return False
    return True


def _build_archive_caption(content_type: str, shortcode: Optional[str], url: str, caption: Optional[str]) -> str:
    plat = crud.content_type_to_platform(content_type) or "media"
    tags = f"#{plat} #{content_type}"
    id_line = f"\nID: {shortcode}" if shortcode else ""
    url_line = f"\n🔗 {url}" if url and url.startswith("http") else ""
    body = (caption or "").strip()
    if body:
        body = body[:650]
        return f"{tags}{id_line}{url_line}\n\n{body}"[:1020]
    return f"{tags}{id_line}{url_line}"[:1020]


def _clean_chat_id_text(raw: str) -> str:
    """Strips spaces and invisible Unicode/RTL bidi characters copied from Telegram clients."""
    return re.sub(r"[\s\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]+", "", raw or "")


def channel_id_candidates(raw_id: int | str) -> List[int]:
    """Generates normalized Telegram channel ID candidates (handles missing -100 prefix)."""
    s = _clean_chat_id_text(str(raw_id))
    if not re.fullmatch(r"-?\d{5,20}", s):
        return []
    val = int(s)
    cands = [val]
    abs_s = s.lstrip("-")
    if not s.startswith("-100"):
        cands.append(int(f"-100{abs_s}"))
    if not s.startswith("-"):
        cands.append(-val)
    # Deduplicate preserving order
    return list(dict.fromkeys(cands))


async def verify_channel_access(bot: Bot, chat_id: int | str) -> Tuple[bool, str, str, Optional[int]]:
    """
    Verifies the bot can see the channel and has admin permission to post messages.
    Auto-normalizes bare numeric IDs (adds -100 prefix if needed).
    Returns (ok, channel_title, status_message, resolved_chat_id).
    """
    candidates = channel_id_candidates(chat_id)
    if not candidates:
        return False, str(chat_id), "آیدی عددی کانال نامعتبر است (مثال: -1001234567890).", None

    last_err = ""
    for cid in candidates:
        try:
            chat = await bot.get_chat(cid)
            title = chat.title or str(chat.id)
            if chat.type not in ("channel", "supergroup", "group"):
                return False, title, "این مورد کانال یا گروه نیست.", None
            me = await bot.get_me()
            member = await bot.get_chat_member(chat.id, me.id)
            if member.status == "creator":
                return True, title, "اتصال موفق (سازنده کانال).", chat.id
            if member.status != "administrator":
                return False, title, "ربات هنوز ادمین این کانال نیست! لطفاً ابتدا ربات را با دسترسی ارسال پیام ادمین کنید.", chat.id
            if chat.type == "channel" and not getattr(member, "can_post_messages", False):
                record_channel_failure(chat.id, "not enough rights: can_post_messages missing")
                return False, title, "ربات ادمین است اما مجوز «ارسال پیام (Post Messages)» ندارد.", chat.id

            # Live test ping & immediate delete
            ping = await bot.send_message(chat_id=chat.id, text="✅ تست اتصال کانال آرشیو دانلودچی...")
            try:
                await bot.delete_message(chat_id=chat.id, message_id=ping.message_id)
            except Exception:
                pass
            record_channel_success(chat.id)
            return True, title, "اتصال و مجوز ارسال با موفقیت تایید شد!", chat.id
        except Exception as e:
            last_err = str(e)
            continue

    return False, str(chat_id), f"کانال پیدا نشد یا ربات عضو آن نیست ({last_err[:100]})", None


async def _upload_items_to_channel(
    bot: Bot,
    channel_id: int,
    result,
    archive_caption: str,
    send_as_file: bool = False,
) -> Tuple[List[int], List[Dict[str, Any]]]:
    """Uploads downloaded media result once to a channel; returns (message_ids, media_records)."""
    items = result.items
    msg_ids: List[int] = []
    records: List[Dict[str, Any]] = []

    if len(items) > 1:
        CHUNK = 10
        for start in range(0, len(items), CHUNK):
            chunk = items[start:start + CHUNK]
            group = []
            for idx, it in enumerate(chunk):
                cap = archive_caption if (start == 0 and idx == 0) else ""
                f = FSInputFile(it.file_path, filename=brand_filename(it.file_name))
                if send_as_file:
                    group.append(InputMediaDocument(media=f, caption=cap, parse_mode=None, disable_content_type_detection=True))
                elif it.media_type == "video":
                    group.append(InputMediaVideo(media=f, caption=cap, parse_mode=None))
                else:
                    group.append(InputMediaPhoto(media=f, caption=cap, parse_mode=None))
            sent_msgs = await bot.send_media_group(chat_id=channel_id, media=group)
            for it, msg in zip(chunk, sent_msgs):
                msg_ids.append(msg.message_id)
                f_id = (
                    msg.document.file_id if msg.document
                    else (msg.video.file_id if msg.video else (msg.photo[-1].file_id if msg.photo else ""))
                )
                records.append({
                    "type": "document" if send_as_file else it.media_type,
                    "file_id": f_id,
                    "file_name": it.file_name,
                    "file_size": it.file_size,
                })
        return msg_ids, records

    if len(items) == 1:
        it = items[0]
        if it.media_type == "audio":
            audio_f = FSInputFile(it.file_path, filename=brand_filename(it.file_name))
            thumb_f = (
                FSInputFile(it.thumbnail_path, filename="cover.jpg")
                if it.thumbnail_path and it.thumbnail_path.exists()
                else None
            )
            msg = await bot.send_audio(
                chat_id=channel_id,
                audio=audio_f,
                title=brand_title(it.title or it.file_path.stem),
                performer=it.performer or "دانلودچی",
                duration=int(round(float(it.duration))) if it.duration is not None else None,
                thumbnail=thumb_f,
                caption=archive_caption,
                parse_mode=None,
            )
            msg_ids.append(msg.message_id)
            records.append({
                "type": "audio",
                "file_id": msg.audio.file_id if msg.audio else "",
                "file_name": it.file_name,
                "file_size": it.file_size,
                "title": it.title,
                "performer": it.performer,
            })
        elif send_as_file:
            doc_f = FSInputFile(it.file_path, filename=brand_filename(it.file_name))
            msg = await bot.send_document(
                chat_id=channel_id,
                document=doc_f,
                caption=archive_caption,
                parse_mode=None,
                disable_content_type_detection=True,
            )
            msg_ids.append(msg.message_id)
            f_id = (
                msg.document.file_id if msg.document
                else (msg.video.file_id if msg.video else (msg.photo[-1].file_id if msg.photo else ""))
            )
            records.append({
                "type": "document",
                "file_id": f_id,
                "file_name": it.file_name,
                "file_size": it.file_size,
            })
        elif it.media_type == "video":
            vid_f = FSInputFile(it.file_path, filename=brand_filename(it.file_name))
            msg = await bot.send_video(
                chat_id=channel_id,
                video=vid_f,
                caption=archive_caption,
                width=int(it.width) if it.width else None,
                height=int(it.height) if it.height else None,
                duration=int(round(float(it.duration))) if it.duration is not None else None,
                supports_streaming=True,
                parse_mode=None,
            )
            msg_ids.append(msg.message_id)
            records.append({
                "type": "video",
                "file_id": msg.video.file_id if msg.video else "",
                "file_name": it.file_name,
                "file_size": it.file_size,
            })
        else:
            ph_f = FSInputFile(it.file_path, filename=brand_filename(it.file_name))
            msg = await bot.send_photo(
                chat_id=channel_id,
                photo=ph_f,
                caption=archive_caption,
                parse_mode=None,
            )
            msg_ids.append(msg.message_id)
            records.append({
                "type": "photo",
                "file_id": msg.photo[-1].file_id if msg.photo else "",
                "file_name": it.file_name,
                "file_size": it.file_size,
            })

    return msg_ids, records


async def _mirror_messages(
    bot: Bot,
    from_chat_id: int,
    to_chat_id: int,
    message_ids: List[int],
) -> List[int]:
    """Mirrors already-uploaded archive messages to backup channel using ZERO upload bandwidth."""
    mirrored_ids: List[int] = []
    if not message_ids or from_chat_id == to_chat_id:
        return mirrored_ids
    try:
        if len(message_ids) > 1 and hasattr(bot, "copy_messages"):
            res = await bot.copy_messages(chat_id=to_chat_id, from_chat_id=from_chat_id, message_ids=message_ids)
            return [m.message_id for m in res]
    except Exception as e:
        logger.debug(f"Batch copy_messages fallback to single copy: {e}")

    for mid in message_ids:
        try:
            copied = await bot.copy_message(chat_id=to_chat_id, from_chat_id=from_chat_id, message_id=mid)
            mirrored_ids.append(copied.message_id)
        except Exception as e:
            logger.warning(f"Backup archive mirror failed for msg {mid} ({from_chat_id} -> {to_chat_id}): {e}")
    return mirrored_ids


async def archive_and_mirror_upload(
    bot: Bot,
    job,
    result,
    cache_key: Optional[str],
) -> Optional[List[Dict[str, Any]]]:
    """
    Uploads fresh media ONCE to Primary Archive Channel, mirrors to Backup Archive Channel
    (zero extra bandwidth!), persists ArchivedMedia forever, and returns media_records with file_ids
    so delivering to the user also uses ZERO extra upload bandwidth.
    Returns None cleanly if archiving is disabled/unconfigured or both channels fail.
    """
    if not cache_key or not result or not result.items:
        return None
    # Skip if user requested audio-only extraction from a video (we only archive canonical files)
    if getattr(job, "media_format", "video") == "audio" and result.items[0].media_type == "video":
        return None
    if getattr(job, "media_format", "video") == "both":
        return None

    cfg = await get_archive_config()
    if not should_archive_content(cfg, result.content_type):
        return None

    primary_id = cfg["primary_id"]
    backup_id = cfg["backup_id"]
    send_as_file = bool(getattr(job, "send_as_file", False))
    arch_caption = _build_archive_caption(result.content_type, result.shortcode, job.url, result.caption)

    saved_primary_id = None
    saved_primary_msgs: List[int] = []
    saved_backup_id = None
    saved_backup_msgs: List[int] = []
    records: List[Dict[str, Any]] = []

    if primary_id and not is_channel_in_cooldown(primary_id):
        try:
            p_msgs, records = await _upload_items_to_channel(bot, primary_id, result, arch_caption, send_as_file=send_as_file)
            saved_primary_id = primary_id
            saved_primary_msgs = p_msgs
            record_channel_success(primary_id)
            logger.info(f"Archived {cache_key} to PRIMARY channel {primary_id} ({len(p_msgs)} msg)")
        except Exception as e:
            record_channel_failure(primary_id, e)
            logger.warning(f"Primary archive upload failed ({primary_id}) for {cache_key}: {e}")

    # Mirror from primary -> backup (0 upload bandwidth!), OR failover upload to backup if primary failed/in cooldown
    if backup_id and backup_id != primary_id and not is_channel_in_cooldown(backup_id):
        if saved_primary_msgs and saved_primary_id:
            saved_backup_msgs = await _mirror_messages(bot, saved_primary_id, backup_id, saved_primary_msgs)
            if saved_backup_msgs:
                saved_backup_id = backup_id
                record_channel_success(backup_id)
                logger.info(f"Mirrored {cache_key} to BACKUP channel {backup_id} ({len(saved_backup_msgs)} msg)")
            else:
                record_channel_failure(backup_id, "mirror copy returned empty")
        else:
            try:
                b_msgs, records = await _upload_items_to_channel(bot, backup_id, result, arch_caption, send_as_file=send_as_file)
                saved_backup_id = backup_id
                saved_backup_msgs = b_msgs
                record_channel_success(backup_id)
                logger.info(f"Failover archived {cache_key} to BACKUP channel {backup_id} ({len(b_msgs)} msg)")
            except Exception as e:
                record_channel_failure(backup_id, e)
                logger.warning(f"Backup archive upload failed ({backup_id}) for {cache_key}: {e}")

    if not records:
        return None

    total_size = sum(it.file_size for it in result.items)
    audio_file_id = next((m["file_id"] for m in records if m.get("type") == "audio"), None)

    async with get_db_session() as session:
        await crud.save_archived_media(
            session=session,
            cache_key=cache_key,
            content_type="document" if send_as_file else result.content_type,
            media_data=records,
            caption=result.caption,
            audio_file_id=audio_file_id,
            primary_channel_id=saved_primary_id,
            primary_message_ids=saved_primary_msgs or None,
            backup_channel_id=saved_backup_id,
            backup_message_ids=saved_backup_msgs or None,
            total_size=total_size,
        )
    return records


def mask_secret(val: str) -> str:
    """Masks sensitive strings (like API_HASH) for safe display inside Telegram."""
    v = (val or "").strip()
    if not v:
        return ""
    if len(v) <= 8:
        return "•" * len(v)
    return f"{v[:4]}{'•' * min(12, len(v) - 8)}{v[-4:]}"


def update_env_key(key: str, value: str, env_path: Optional[Path] = None) -> bool:
    """Safely updates a single allowlisted key inside .env without touching any other line."""
    if key not in _ENV_SYNC_ALLOWLIST:
        return False
    # Guard against newline injection
    clean_val = re.sub(r"[\r\n]", "", str(value or "").strip())
    target = env_path or (BASE_DIR / ".env")
    if not target.exists():
        try:
            target.write_text(f"{key}={clean_val}\n", encoding="utf-8")
            return True
        except Exception as e:
            logger.warning(f"Failed creating .env for {key}: {e}")
            return False

    try:
        lines = target.read_text(encoding="utf-8").splitlines()
        pattern = re.compile(rf"^\s*{re.escape(key)}\s*=")
        updated = False
        new_lines = []
        for line in lines:
            if pattern.match(line):
                new_lines.append(f"{key}={clean_val}")
                updated = True
            else:
                new_lines.append(line)
        if not updated:
            new_lines.append(f"{key}={clean_val}")
        target.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
        return True
    except Exception as e:
        logger.warning(f"Failed updating .env key {key}: {e}")
        return False


async def is_auto_compress_enabled() -> bool:
    async with get_db_session() as session:
        raw = await crud.get_system_setting(session, KEY_AUTO_COMPRESS, "true")
    return _to_bool(raw, default=True)


async def toggle_auto_compress() -> bool:
    return await toggle_archive_setting(KEY_AUTO_COMPRESS, default=True)


async def get_telegram_api_config() -> Dict[str, Any]:
    """Reads TELEGRAM_API_ID, TELEGRAM_API_HASH, LOCAL_BOT_API_URL, and auto_compress_50mb."""
    async with get_db_session() as session:
        db_api_id = await crud.get_system_setting(session, KEY_API_ID, None)
        db_api_hash = await crud.get_system_setting(session, KEY_API_HASH, None)
        db_local_url = await crud.get_system_setting(session, KEY_LOCAL_API_URL, None)
        db_compress = await crud.get_system_setting(session, KEY_AUTO_COMPRESS, "true")

    api_id = str(db_api_id).strip() if db_api_id not in (None, "") else str(settings.TELEGRAM_API_ID or "").strip()
    api_hash = str(db_api_hash).strip() if db_api_hash not in (None, "") else str(settings.TELEGRAM_API_HASH or "").strip()
    local_url = (
        str(db_local_url).strip()
        if db_local_url is not None
        else str(settings.LOCAL_BOT_API_URL or "").strip()
    )
    return {
        "api_id": api_id,
        "api_hash": api_hash,
        "local_api_url": local_url,
        "auto_compress": _to_bool(db_compress, default=True),
    }


async def save_telegram_api_setting(env_key: str, value: str) -> None:
    """Saves setting both in SystemSetting (DB) and .env (safe allowlist)."""
    db_map = {
        "TELEGRAM_API_ID": KEY_API_ID,
        "TELEGRAM_API_HASH": KEY_API_HASH,
        "LOCAL_BOT_API_URL": KEY_LOCAL_API_URL,
    }
    if env_key not in db_map:
        return
    clean_val = re.sub(r"[\r\n]", "", str(value or "").strip())
    async with get_db_session() as session:
        await crud.set_system_setting(session, db_map[env_key], clean_val)
    update_env_key(env_key, clean_val)
    if env_key == "TELEGRAM_API_ID":
        settings.TELEGRAM_API_ID = clean_val
    elif env_key == "TELEGRAM_API_HASH":
        settings.TELEGRAM_API_HASH = clean_val
    elif env_key == "LOCAL_BOT_API_URL":
        settings.LOCAL_BOT_API_URL = clean_val or None


async def test_local_bot_api_url(base_url: str, bot_token: str) -> Tuple[bool, str]:
    """Quickly checks whether a Local Bot API Server responds at base_url."""
    clean = (base_url or "").strip().rstrip("/")
    if not clean or not re.match(r"^https?://[^\s/]+(?::\d+)?(?:/[^\s]*)?$", clean, re.IGNORECASE):
        return False, "فرمت آدرس نامعتبر است (مثال: http://127.0.0.1:8081)."
    endpoint = f"{clean}/bot{bot_token}/getMe"
    try:
        timeout = aiohttp.ClientTimeout(total=6)
        async with aiohttp.ClientSession(timeout=timeout) as sess:
            async with sess.get(endpoint) as resp:
                data = await resp.json(content_type=None)
                if resp.status == 200 and isinstance(data, dict) and data.get("ok"):
                    uname = (data.get("result") or {}).get("username") or ""
                    return True, f"اتصال به Local Bot API موفق بود! (@{uname})"
                return False, f"پاسخ غیرمنتظره از سرور (HTTP {resp.status})."
    except Exception as e:
        return False, f"سرور در دسترس نیست: {str(e)[:90]}"


async def copy_from_archive_failover(
    bot: Bot,
    to_chat_id: int,
    archived: ArchivedMedia,
    caption: str = "",
    reply_markup=None,
) -> bool:
    """
    Fallback when cached file_id fails or expires: copies directly from Primary Archive Channel,
    automatically failing over to Backup Archive Channel if Primary message was deleted/inaccessible.
    """
    sources: List[Tuple[str, Optional[int], Optional[str]]] = [
        ("PRIMARY", archived.primary_channel_id, archived.primary_message_ids_json),
        ("BACKUP", archived.backup_channel_id, archived.backup_message_ids_json),
    ]
    for label, ch_id, msgs_json in sources:
        if not ch_id or not msgs_json or is_channel_in_cooldown(ch_id):
            continue
        try:
            msg_ids = json.loads(msgs_json)
            if not isinstance(msg_ids, list) or not msg_ids:
                continue
            if len(msg_ids) == 1:
                await bot.copy_message(
                    chat_id=to_chat_id,
                    from_chat_id=ch_id,
                    message_id=int(msg_ids[0]),
                    caption=caption[:1024] if caption else None,
                    reply_markup=reply_markup,
                    parse_mode=None,
                )
            else:
                if hasattr(bot, "copy_messages"):
                    await bot.copy_messages(
                        chat_id=to_chat_id,
                        from_chat_id=ch_id,
                        message_ids=[int(m) for m in msg_ids],
                    )
                else:
                    for mid in msg_ids:
                        await bot.copy_message(chat_id=to_chat_id, from_chat_id=ch_id, message_id=int(mid))
                if reply_markup:
                    await bot.send_message(
                        chat_id=to_chat_id,
                        text="✨ گزینه‌های بیشتر برای این محتوا:",
                        reply_markup=reply_markup,
                    )
            record_channel_success(ch_id)
            logger.info(f"Delivered {archived.cache_key} via {label} archive channel {ch_id}")
            return True
        except Exception as e:
            record_channel_failure(ch_id, e)
            logger.warning(f"Copy from {label} archive channel {ch_id} failed for {archived.cache_key}: {e}")
    return False
