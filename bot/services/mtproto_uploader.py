import asyncio
import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from aiogram import Bot

from bot.config import settings
from bot.database import crud
from bot.database.session import get_db_session
from bot.services.archive import (
    _build_archive_caption,
    _mirror_messages,
    get_archive_config,
    get_telegram_api_config,
    is_channel_in_cooldown,
    record_channel_failure,
    record_channel_success,
    should_archive_content,
)

from bot.utils.telegram_helpers import brand_title, brand_filename

logger = logging.getLogger(__name__)

# Telegram MTProto upload limit for bots (standard Bot API is 50 MB)
MTPROTO_MAX_BYTES = 2000 * 1024 * 1024  # ~2 GB

try:
    from telethon import TelegramClient
    from telethon.tl.types import DocumentAttributeAudio, DocumentAttributeFilename, DocumentAttributeVideo
    _TELETHON_AVAILABLE = True
except ImportError:
    TelegramClient = None  # type: ignore
    DocumentAttributeAudio = None  # type: ignore
    DocumentAttributeFilename = None  # type: ignore
    DocumentAttributeVideo = None  # type: ignore
    _TELETHON_AVAILABLE = False


def is_telethon_installed() -> bool:
    return _TELETHON_AVAILABLE


def _build_media_attributes(it, send_as_file: bool = False) -> list:
    """Builds proper Telegram MTProto video/audio/filename attributes with bot username branding."""
    if not _TELETHON_AVAILABLE:
        return []
    raw_name = getattr(it, "file_name", None) or (it.file_path.name if getattr(it, "file_path", None) else "file")
    fname_attr = DocumentAttributeFilename(file_name=brand_filename(raw_name))
    if send_as_file:
        return [fname_attr]
    dur = int(round(float(it.duration))) if getattr(it, "duration", None) else 0
    if it.media_type == "video":
        w = int(it.width) if getattr(it, "width", None) else 0
        h = int(it.height) if getattr(it, "height", None) else 0
        return [
            DocumentAttributeVideo(
                duration=dur,
                w=w,
                h=h,
                supports_streaming=True,
            ),
            fname_attr,
        ]
    if it.media_type == "audio":
        return [
            DocumentAttributeAudio(
                duration=dur,
                title=brand_title(getattr(it, "title", None) or it.file_path.stem, max_len=120),
                performer=(getattr(it, "performer", None) or "دانلودچی")[:64],
            ),
            fname_attr,
        ]
    return [fname_attr]


class MTProtoUploader:
    """
    In-process pure-Python MTProto uploader (via Telethon using the bot's own BOT_TOKEN + API_ID/API_HASH).
    Lifts Telegram's 50 MB Bot API upload cap up to 2 GB with NO Docker and NO telegram-bot-api.exe required!
    Lazily connects only when a >48.5 MB file needs uploading (or when admin presses Test).
    """

    def __init__(self):
        self._client = None
        self._connected_key: Optional[Tuple[int, str, str]] = None
        self._lock = asyncio.Lock()

    async def is_ready(self) -> bool:
        """Returns True if Telethon is installed AND API_ID + API_HASH + BOT_TOKEN are configured."""
        if not _TELETHON_AVAILABLE:
            return False
        cfg = await get_telegram_api_config()
        api_id = (cfg.get("api_id") or "").strip()
        api_hash = (cfg.get("api_hash") or "").strip()
        bot_token = (settings.BOT_TOKEN or "").strip()
        return bool(api_id.isdigit() and re.fullmatch(r"[0-9a-fA-F]{32}", api_hash) and ":" in bot_token)

    async def _ensure_client(self):
        if not _TELETHON_AVAILABLE:
            raise RuntimeError("کتابخانه telethon نصب نشده است.")
        cfg = await get_telegram_api_config()
        api_id_str = (cfg.get("api_id") or "").strip()
        api_hash = (cfg.get("api_hash") or "").strip()
        bot_token = (settings.BOT_TOKEN or "").strip()

        if not api_id_str.isdigit() or not re.fullmatch(r"[0-9a-fA-F]{32}", api_hash):
            raise RuntimeError("API_ID یا API_HASH هنوز ثبت نشده یا نامعتبر است.")
        if not bot_token or ":" not in bot_token:
            raise RuntimeError("BOT_TOKEN نامعتبر است.")

        api_id = int(api_id_str)
        desired_key = (api_id, api_hash, bot_token)

        if self._client is not None and self._connected_key == desired_key and self._client.is_connected():
            return self._client

        await self.stop()

        settings.DATA_DIR.mkdir(parents=True, exist_ok=True)
        session_path = str(settings.DATA_DIR / "mtproto_uploader")
        client = TelegramClient(session_path, api_id, api_hash)
        await client.start(bot_token=bot_token)
        self._client = client
        self._connected_key = desired_key
        logger.info("MTProtoUploader connected cleanly (2GB upload limit active).")
        return client

    async def stop(self):
        if self._client is not None:
            try:
                await self._client.disconnect()
            except Exception:
                pass
            self._client = None
            self._connected_key = None

    async def test_connection(self) -> Tuple[bool, str]:
        """Tests MTProto login using stored API_ID, API_HASH, and BOT_TOKEN."""
        if not _TELETHON_AVAILABLE:
            return False, "پکیج telethon نصب نیست (pip install telethon)."
        async with self._lock:
            try:
                client = await self._ensure_client()
                me = await client.get_me()
                uname = getattr(me, "username", "") or getattr(me, "id", "")
                return True, f"اتصال MTProto موفق بود! (@{uname}) — سقف آپلود تا ۲ گیگابایت فعال است."
            except Exception as e:
                await self.stop()
                return False, f"خطا در اتصال MTProto: {str(e)[:120]}"

    async def _send_items_to_entity(
        self,
        client,
        target_chat_id: int,
        result,
        caption: str,
        send_as_file: bool = False,
    ) -> List[int]:
        msg_ids: List[int] = []
        for idx, it in enumerate(result.items):
            if not it.file_path or not it.file_path.exists():
                continue
            attrs = _build_media_attributes(it, send_as_file=send_as_file)
            thumb = (
                str(it.thumbnail_path)
                if getattr(it, "thumbnail_path", None) and it.thumbnail_path.exists()
                else None
            )
            cap = caption[:1020] if idx == 0 else ""
            sent = await client.send_file(
                entity=int(target_chat_id),
                file=str(it.file_path),
                caption=cap,
                thumb=thumb,
                attributes=attrs or None,
                supports_streaming=(it.media_type == "video" and not send_as_file),
                force_document=bool(send_as_file),
                part_size_kb=512,
            )
            if isinstance(sent, list):
                msg_ids.extend(m.id for m in sent)
            elif sent is not None:
                msg_ids.append(sent.id)
        return msg_ids

    async def upload_and_deliver_large(
        self,
        bot: Bot,
        job,
        result,
        cache_key: Optional[str],
        user_caption: str = "",
        reply_markup=None,
    ) -> Tuple[bool, List[Dict[str, Any]]]:
        """
        Uploads >48.5 MB media via MTProto (up to 2 GB) WITHOUT needing Local Bot API Server:
        1. If Archive Channel(s) configured: upload ONCE to Primary Archive Channel,
           mirror to Backup via aiogram copy_message (0 upload bandwidth),
           save permanent ArchivedMedia, and deliver to user via copy_message!
        2. If NO Archive Channel configured (or both channels down): upload directly to user chat_id via MTProto!
        Returns (delivered_ok, media_records_for_db).
        """
        if not await self.is_ready():
            return False, []

        send_as_file = bool(getattr(job, "send_as_file", False))
        cfg = await get_archive_config()
        use_archive = should_archive_content(cfg, result.content_type)
        primary_id = cfg["primary_id"] if use_archive else None
        backup_id = cfg["backup_id"] if use_archive else None
        arch_caption = _build_archive_caption(result.content_type, result.shortcode, job.url, result.caption)

        saved_primary_id = None
        saved_primary_msgs: List[int] = []
        saved_backup_id = None
        saved_backup_msgs: List[int] = []

        async with self._lock:
            try:
                client = await self._ensure_client()
            except Exception as e:
                logger.warning(f"MTProto connect failed for job {job.job_id}: {e}")
                return False, []

            # Step A: Try uploading ONCE to Primary Archive Channel
            if primary_id and not is_channel_in_cooldown(primary_id):
                try:
                    saved_primary_msgs = await self._send_items_to_entity(
                        client, primary_id, result, arch_caption, send_as_file=send_as_file
                    )
                    if saved_primary_msgs:
                        saved_primary_id = primary_id
                        record_channel_success(primary_id)
                        logger.info(f"MTProto uploaded >50MB {cache_key} to PRIMARY {primary_id} ({len(saved_primary_msgs)} msg)")
                except Exception as e:
                    record_channel_failure(primary_id, e)
                    logger.warning(f"MTProto upload to PRIMARY {primary_id} failed: {e}")

            # Step B: Mirror Primary -> Backup (0 bandwidth) OR failover upload to Backup
            if backup_id and backup_id != primary_id and not is_channel_in_cooldown(backup_id):
                if saved_primary_msgs and saved_primary_id:
                    saved_backup_msgs = await _mirror_messages(bot, saved_primary_id, backup_id, saved_primary_msgs)
                    if saved_backup_msgs:
                        saved_backup_id = backup_id
                        record_channel_success(backup_id)
                else:
                    try:
                        saved_backup_msgs = await self._send_items_to_entity(
                            client, backup_id, result, arch_caption, send_as_file=send_as_file
                        )
                        if saved_backup_msgs:
                            saved_backup_id = backup_id
                            record_channel_success(backup_id)
                            logger.info(f"MTProto failover uploaded >50MB {cache_key} to BACKUP {backup_id}")
                    except Exception as e:
                        record_channel_failure(backup_id, e)
                        logger.warning(f"MTProto upload to BACKUP {backup_id} failed: {e}")

            # Step C: Deliver to user via aiogram copy_message from archive (0 extra upload bandwidth!)
            source_ch = saved_primary_id or saved_backup_id
            source_msgs = saved_primary_msgs if saved_primary_id else saved_backup_msgs

            records: List[Dict[str, Any]] = [
                {
                    "type": "document" if send_as_file else it.media_type,
                    "file_id": "",  # Delivered via permanent archive copy_message
                    "file_name": it.file_name,
                    "file_size": it.file_size,
                    "title": getattr(it, "title", None),
                    "performer": getattr(it, "performer", None),
                }
                for it in result.items
            ]

            if source_ch and source_msgs:
                try:
                    if len(source_msgs) == 1:
                        await bot.copy_message(
                            chat_id=job.chat_id,
                            from_chat_id=source_ch,
                            message_id=int(source_msgs[0]),
                            caption=user_caption[:1024] if user_caption else None,
                            reply_markup=reply_markup,
                            parse_mode=None,
                        )
                    else:
                        if hasattr(bot, "copy_messages"):
                            await bot.copy_messages(
                                chat_id=job.chat_id,
                                from_chat_id=source_ch,
                                message_ids=[int(m) for m in source_msgs],
                            )
                        else:
                            for mid in source_msgs:
                                await bot.copy_message(chat_id=job.chat_id, from_chat_id=source_ch, message_id=int(mid))
                        if reply_markup:
                            await bot.send_message(
                                chat_id=job.chat_id,
                                text="✨ گزینه‌های بیشتر برای این محتوا:",
                                reply_markup=reply_markup,
                            )

                    # Persist permanent archive record so future requests cost 0 bandwidth & 0 download time!
                    if cache_key:
                        total_size = sum(it.file_size for it in result.items)
                        async with get_db_session() as session:
                            await crud.save_archived_media(
                                session=session,
                                cache_key=cache_key,
                                content_type="document" if send_as_file else result.content_type,
                                media_data=records,
                                caption=result.caption,
                                primary_channel_id=saved_primary_id,
                                primary_message_ids=saved_primary_msgs or None,
                                backup_channel_id=saved_backup_id,
                                backup_message_ids=saved_backup_msgs or None,
                                total_size=total_size,
                            )
                    return True, records
                except Exception as e:
                    logger.warning(f"copy_message from archive failed after MTProto upload: {e}")

            # Step D: No archive channel available (or both down) -> upload directly to user chat via MTProto!
            try:
                direct_msgs = await self._send_items_to_entity(
                    client, job.chat_id, result, user_caption, send_as_file=send_as_file
                )
                if direct_msgs:
                    logger.info(f"MTProto direct-delivered >50MB file to chat {job.chat_id}")
                    if reply_markup:
                        try:
                            await bot.send_message(
                                chat_id=job.chat_id,
                                text="✨ گزینه‌های بیشتر برای این محتوا:",
                                reply_markup=reply_markup,
                            )
                        except Exception:
                            pass
                    return True, records
            except Exception as e:
                logger.error(f"MTProto direct delivery failed for chat {job.chat_id}: {e}")

        return False, []


mtproto_uploader = MTProtoUploader()
