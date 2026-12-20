import asyncio
import json
import logging
import re
import urllib.parse
from typing import Dict, Optional, Set, List
from aiogram import Bot
from aiogram.types import (
    FSInputFile, InputMediaPhoto, InputMediaVideo, InputMediaDocument,
    InlineKeyboardMarkup, InlineKeyboardButton
)
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError

from bot.config import settings
from bot.database.session import get_db_session
from bot.database import crud
from bot.queue.job import DownloadJob, JobStatus
from bot.downloader.instagram import downloader, DownloadResult
from bot.downloader.account_pool import account_pool
from bot.downloader.audio import extract_audio_from_video
from bot.downloader.video_optimizer import compress_video_under_limit, TELEGRAM_MAX_STANDARD_BYTES
from bot.services.archive import archive_and_mirror_upload, copy_from_archive_failover, is_auto_compress_enabled
from bot.services.mtproto_uploader import mtproto_uploader
from bot.utils.keyboards import ikb_btn
from bot.utils.telegram_helpers import safe_chat_action, strip_md, brand_title, brand_filename

logger = logging.getLogger(__name__)


def _format_caption(raw_caption: Optional[str]) -> str:
    bot_username = settings.BOT_USERNAME
    watermark = f"\n\n🆔 @{bot_username}" if bot_username else ""
    if not raw_caption:
        return f"✅ دانلود شده توسط @{bot_username}" if bot_username else "✅ دانلود شده با ربات دانلودچی"
    clean = raw_caption.strip()
    max_len = 1024 - len(watermark)
    if len(clean) > max_len:
        clean = clean[:max_len - 3] + "..."
    return f"{clean}{watermark}"


def _audio_performer() -> str:
    return f"دانلودچی | @{settings.BOT_USERNAME}" if settings.BOT_USERNAME else "دانلودچی"


class DownloadQueueManager:
    def __init__(self):
        self.queue: asyncio.Queue[DownloadJob] = asyncio.Queue()
        self.active_jobs: Dict[str, DownloadJob] = {}
        self.processing_urls: Set[str] = set()
        self._downloading_locks: Dict[str, asyncio.Event] = {}
        self._locks_mutex = asyncio.Lock()
        self.workers: List[asyncio.Task] = []
        self.bot: Optional[Bot] = None
        self._is_running = False

    def start(self, bot: Bot):
        """Starts worker pool tasks."""
        self.bot = bot
        self._is_running = True
        num_workers = max(1, settings.MAX_CONCURRENT_DOWNLOADS)
        for i in range(num_workers):
            task = asyncio.create_task(self._worker_loop(i + 1))
            self.workers.append(task)
        logger.info(f"Download Queue Manager started with {num_workers} workers.")

    async def stop(self):
        """Stops workers gracefully."""
        self._is_running = False
        for task in self.workers:
            task.cancel()
        await asyncio.gather(*self.workers, return_exceptions=True)
        self.workers.clear()
        logger.info("Download Queue Manager stopped.")

    def is_url_processing(self, url: str) -> bool:
        return url in self.processing_urls

    def is_user_processing_url(self, user_id: int, url: str) -> bool:
        """Checks if THIS specific user already has a pending or active job for this URL."""
        clean_url = url.split('?')[0].rstrip('/')
        for j in self.active_jobs.values():
            if j.user_id == user_id and j.status in (JobStatus.QUEUED, JobStatus.DOWNLOADING, JobStatus.SENDING):
                j_clean = j.url.split('?')[0].rstrip('/')
                if j_clean == clean_url:
                    return True
        return False

    def get_user_active_jobs_count(self, user_id: int) -> int:
        """Returns the number of queued or downloading jobs for a specific user."""
        return sum(
            1 for j in self.active_jobs.values()
            if j.user_id == user_id and j.status in (JobStatus.QUEUED, JobStatus.DOWNLOADING, JobStatus.SENDING)
        )

    def get_queued_count(self) -> int:
        """Returns count of jobs waiting in queue."""
        return sum(1 for j in self.active_jobs.values() if j.status == JobStatus.QUEUED)

    def get_active_downloading_count(self) -> int:
        """Returns count of jobs currently being actively downloaded or sent."""
        return sum(1 for j in self.active_jobs.values() if j.status in (JobStatus.DOWNLOADING, JobStatus.SENDING))

    def is_worker_available(self) -> bool:
        """Checks if there is an idle worker ready to download immediately."""
        num_workers = len(self.workers) if self.workers else settings.MAX_CONCURRENT_DOWNLOADS
        return self.get_active_downloading_count() < num_workers

    def get_total_ahead_count(self) -> int:
        """Returns total count of active jobs ahead (queued + downloading/sending)."""
        return self.get_queued_count() + self.get_active_downloading_count()

    def get_queue_position(self, job_id: str) -> int:
        pos = 1
        for j in self.active_jobs.values():
            if j.job_id == job_id:
                break
            if j.status in (JobStatus.QUEUED, JobStatus.DOWNLOADING, JobStatus.SENDING):
                pos += 1
        return pos

    async def enqueue_job(self, job: DownloadJob):
        """Adds job to active tracker and queue."""
        self.active_jobs[job.job_id] = job
        self.processing_urls.add(job.url)
        await self.queue.put(job)

    async def _worker_loop(self, worker_id: int):
        logger.info(f"Worker {worker_id} ready.")
        while self._is_running:
            try:
                job = await self.queue.get()
            except asyncio.CancelledError:
                break

            try:
                await self._process_job(worker_id, job)
            except Exception as e:
                logger.error(f"Worker {worker_id} unhandled error on job {job.job_id}: {e}", exc_info=True)
                await self._handle_job_failure(job, "خطای سیستمی رخ داد. لطفاً دوباره تلاش کنید.")
            finally:
                self.queue.task_done()
                self.processing_urls.discard(job.url)
                self.active_jobs.pop(job.job_id, None)

    def _compute_cache_key(self, job: DownloadJob) -> Optional[str]:
        """Generates a type-safe cache key to prevent cross-type collisions (e.g. profile vs story)."""
        if job.content_type == 'profile':
            base = f"profile:{job.shortcode}" if job.shortcode else None
        elif job.content_type == 'story':
            # Only cache specific static stories by numeric ID (e.g. username_123456789012)
            # Never cache active live user stories feeds (e.g. instagram.com/stories/username)
            # Use regex to distinguish: username_<6+digit-ID> = cacheable story
            if job.shortcode and re.match(r'^.+_\d{6,}$', job.shortcode):
                base = f"story:{job.shortcode}"
            else:
                base = None  # Don't cache live story feeds (they change constantly)
        elif job.content_type in ('reel', 'post', 'tv', 'spotify', 'music', 'tiktok', 'pinterest', 'soundcloud', 'reddit'):
            base = f"{job.content_type}:{job.shortcode}" if job.shortcode else job.url
        else:
            base = job.shortcode or job.url

        if base and getattr(job, 'send_as_file', False):
            return f"file:{base}"
        return base

    async def _process_job(self, worker_id: int, job: DownloadJob):
        job.status = JobStatus.DOWNLOADING
        cache_key = self._compute_cache_key(job)

        # 1. Check Media Cache First, then Permanent Dual Archive (Primary + Backup failover!)
        if cache_key and not job.target_story_ids:
            async with get_db_session() as session:
                cached = await crud.get_cached_media(session, cache_key)
                if cached:
                    logger.info(f"Worker {worker_id}: Cache HIT for {cache_key} (type: {cached.content_type})")
                    delivered = await self._send_cached_media(job, cached)
                    if delivered:
                        job.status = JobStatus.COMPLETED
                        first_file_id = None
                        try:
                            m_items = json.loads(cached.media_data_json)
                            if m_items and isinstance(m_items, list):
                                first_file_id = m_items[0].get('file_id')
                        except Exception:
                            pass
                        await crud.update_download_status(
                            session=session,
                            download_id=job.download_db_id,
                            status="COMPLETED",
                            file_id=first_file_id,
                            caption=cached.caption
                        )
                        if job.is_group:
                            await crud.increment_group_download(session, job.chat_id)
                        await self._notify_completed(job)
                        return

                # Fallback to permanent ArchivedMedia (survives 3-day cache TTL & DB cache clears!)
                archived = await crud.get_archived_media(session, cache_key)
                if archived:
                    logger.info(f"Worker {worker_id}: Permanent Archive HIT for {cache_key}")
                    delivered = await self._send_cached_media(job, archived)
                    if not delivered:
                        include_cap = getattr(job, 'include_caption', True)
                        cap_txt = _format_caption(archived.caption) if include_cap else ""
                        has_cap = bool(archived.caption and archived.caption.strip())
                        kb = self._build_media_keyboard(
                            job,
                            has_audio=bool(archived.audio_file_id),
                            has_caption=has_cap,
                            is_file=getattr(job, 'send_as_file', False),
                            target_shortcode=job.shortcode,
                        )
                        delivered = await copy_from_archive_failover(
                            self.bot, job.chat_id, archived, caption=cap_txt, reply_markup=kb
                        )
                    if delivered:
                        job.status = JobStatus.COMPLETED
                        first_file_id = None
                        try:
                            m_items = json.loads(archived.media_data_json)
                            if m_items and isinstance(m_items, list):
                                first_file_id = m_items[0].get('file_id')
                        except Exception:
                            pass
                        await crud.update_download_status(
                            session=session,
                            download_id=job.download_db_id,
                            status="COMPLETED",
                            file_id=first_file_id,
                            caption=archived.caption
                        )
                        if job.is_group:
                            await crud.increment_group_download(session, job.chat_id)
                        await self._notify_completed(job)
                        return

        # Concurrent Request Coalescing: If another worker is already downloading this media, wait for it!
        is_primary_downloader = False
        in_flight_event = None
        if cache_key and not job.target_story_ids:
            async with self._locks_mutex:
                in_flight_event = self._downloading_locks.get(cache_key)
                if in_flight_event is None:
                    in_flight_event = asyncio.Event()
                    self._downloading_locks[cache_key] = in_flight_event
                    is_primary_downloader = True

        if not is_primary_downloader and in_flight_event and cache_key:
            logger.info(f"Worker {worker_id}: Media {cache_key} is actively downloading by another worker. Waiting for finish...")
            try:
                await asyncio.wait_for(in_flight_event.wait(), timeout=settings.DOWNLOAD_TIMEOUT_SECONDS)
            except Exception as e:
                logger.warning(f"Worker {worker_id}: Wait for in-flight {cache_key} finished/timeout: {e}")

            # Re-check cache after wait
            async with get_db_session() as session:
                cached = await crud.get_cached_media(session, cache_key)
                if cached:
                    logger.info(f"Worker {worker_id}: Cache HIT after waiting for {cache_key}")
                    delivered = await self._send_cached_media(job, cached)
                    if delivered:
                        job.status = JobStatus.COMPLETED
                        first_file_id = None
                        try:
                            m_items = json.loads(cached.media_data_json)
                            if m_items and isinstance(m_items, list):
                                first_file_id = m_items[0].get('file_id')
                        except Exception:
                            pass
                        await crud.update_download_status(
                            session=session,
                            download_id=job.download_db_id,
                            status="COMPLETED",
                            file_id=first_file_id,
                            caption=cached.caption
                        )
                        if job.is_group:
                            await crud.increment_group_download(session, job.chat_id)
                        await self._notify_completed(job)
                        return
                # No cache hit after wait (primary downloader may have failed) - proceed to download ourselves
                logger.info(f"Worker {worker_id}: No cache after in-flight wait for {cache_key}. Proceeding with independent download.")
                # Become primary downloader so we can unlock after our attempt
                async with self._locks_mutex:
                    if cache_key not in self._downloading_locks:
                        in_flight_event = asyncio.Event()
                        self._downloading_locks[cache_key] = in_flight_event
                        is_primary_downloader = True


        # 2. Show native Telegram chat action & smart platform-aware status update
        if job.content_type in ("spotify", "soundcloud", "music"):
            action = "upload_audio"
        elif job.content_type in ("profile", "pinterest"):
            action = "upload_photo"
        else:
            action = "upload_video"
        await safe_chat_action(self.bot, job.chat_id, action)
        source_labels = {
            "spotify": "اسپاتیفای",
            "music": "سرویس موزیک",
            "tiktok": "تیک‌تاک",
            "pinterest": "پینترست",
            "soundcloud": "ساندکلود",
            "reddit": "ردیت",
        }
        source_label = source_labels.get(job.content_type, "اینستاگرام")
        if job.retries > 0:
            await self._update_job_status(
                job,
                f"🔄 تلاش مجدد ({job.retries + 1}) برای دریافت محتوا از {source_label}..."
            )
        else:
            await self._update_job_status(
                job,
                f"⚡ در حال دانلود از {source_label} با بالاترین کیفیت...\n"
                "⏳ لطفاً چند لحظه منتظر بمانید."
            )

        # 3. Download with timeout
        result: Optional[DownloadResult] = None
        try:
            result = await asyncio.wait_for(
                downloader.download(job.url, target_story_ids=job.target_story_ids),
                timeout=settings.DOWNLOAD_TIMEOUT_SECONDS
            )
        except asyncio.TimeoutError:
            logger.warning(f"Job {job.job_id} timed out after {settings.DOWNLOAD_TIMEOUT_SECONDS}s")
            await self._handle_job_failure(job, f"زمان دانلود از {source_label} بیش از حد مجاز طول کشید. لطفاً دوباره تلاش کنید.")
            return
        except Exception as e:
            logger.error(f"Download exception on {job.job_id}: {e}")
            await self._handle_job_failure(job, f"خطا در دانلود: {str(e)[:100]}")
            return

        if not result or not result.success:
            err_msg = result.error_message if result else "دانلود ناموفق بود."
            is_non_retryable = bool(result and getattr(result, 'non_retryable', False))
            if not is_non_retryable and job.retries < settings.MAX_JOB_RETRIES:
                job.retries += 1
                logger.info(f"Retrying job {job.job_id} (Attempt {job.retries}/{settings.MAX_JOB_RETRIES})")
                if result:
                    result.cleanup()
                await asyncio.sleep(2)
                await self.queue.put(job)
                return
            await self._handle_job_failure(job, err_msg)
            if result:
                result.cleanup()
            return

        # 3.5 Handle oversized files (>48.5 MB) when Local Bot API Server is not enabled:
        # Priority 1: In-process MTProto Uploader (up to 2 GB, zero compression, zero Docker!)
        # Priority 2: Automatic FFmpeg smart compression under 48.5 MB (if toggle is ON)
        mtproto_delivered = False
        mtproto_records: List[Dict] = []
        if not settings.LOCAL_BOT_API_URL and result.items:
            oversized_items = [
                it for it in result.items
                if it.file_path and it.file_path.exists() and it.file_size > TELEGRAM_MAX_STANDARD_BYTES
            ]
            if oversized_items:
                if await mtproto_uploader.is_ready():
                    max_mb = max(it.file_size for it in oversized_items) / (1024 * 1024)
                    await self._update_job_status(
                        job,
                        f"🚀 حجم فایل {max_mb:.0f} مگابایت است؛ در حال آپلود مستقیم تا سقف ۲ گیگابایت (بدون افت کیفیت)..."
                    )
                    include_cap = getattr(job, 'include_caption', True)
                    u_cap = _format_caption(result.caption) if include_cap else ""
                    has_cap = bool(result.caption and result.caption.strip())
                    has_vid = any(it.media_type == 'video' for it in result.items)
                    u_kb = self._build_media_keyboard(
                        job,
                        has_audio=(has_vid and len(result.items) == 1),
                        has_caption=has_cap,
                        is_file=getattr(job, 'send_as_file', False),
                        target_shortcode=job.shortcode,
                    )
                    mtproto_delivered, mtproto_records = await mtproto_uploader.upload_and_deliver_large(
                        self.bot, job, result, cache_key, user_caption=u_cap, reply_markup=u_kb
                    )

                if not mtproto_delivered:
                    oversized_videos = [it for it in oversized_items if it.media_type == 'video']
                    if oversized_videos:
                        if await is_auto_compress_enabled():
                            for it in oversized_videos:
                                mb = it.file_size / (1024 * 1024)
                                await self._update_job_status(
                                    job,
                                    f"🗜 حجم ویدیو {mb:.0f} مگابایت است؛ در حال بهینه‌سازی خودکار برای ارسال..."
                                )
                                orig_name = it.file_name
                                compressed = await compress_video_under_limit(
                                    it.file_path, known_duration=it.duration
                                )
                                if compressed and compressed.exists():
                                    it.file_path = compressed
                                    it.file_name = orig_name if orig_name.lower().endswith(".mp4") else f"{it.file_path.stem.replace('_tg48', '')}.mp4"
                                    it.file_size = compressed.stat().st_size
                        else:
                            logger.info(f"Skipping compression for job {job.job_id} (auto_compress_50mb is OFF).")

        # 4. Upload and deliver (Archive-first: upload ONCE to Primary + mirror to Backup, then send via file_id!)
        job.status = JobStatus.SENDING
        if not mtproto_delivered:
            first_media_type = result.items[0].media_type if result.items else ""
            upload_action = (
                "upload_document" if getattr(job, 'send_as_file', False)
                else ("upload_audio" if first_media_type == 'audio'
                else ("upload_photo" if first_media_type == 'photo' else "upload_video"))
            )
            await safe_chat_action(self.bot, job.chat_id, upload_action)
            await self._update_job_status(
                job,
                "📤 دریافت شد! در حال آپلود و ارسال فایل برای شما..."
            )

        try:
            if mtproto_delivered:
                media_records = mtproto_records
            else:
                media_records = None
                # Upload once to Primary Archive Channel + mirror to Backup Channel (zero extra bandwidth!)
                archived_records = await archive_and_mirror_upload(self.bot, job, result, cache_key)
                if archived_records:
                    class _TempCachedView:
                        def __init__(self, r_list, cap, ctype):
                            self.media_data_json = json.dumps(r_list, ensure_ascii=False)
                            self.caption = cap
                            self.content_type = ctype
                            self.audio_file_id = next((m["file_id"] for m in r_list if m.get("type") == "audio"), None)

                    temp_view = _TempCachedView(archived_records, result.caption, result.content_type)
                    if await self._send_cached_media(job, temp_view):
                        media_records = archived_records

                if not media_records:
                    media_records = await self._send_downloaded_result(job, result)

            job.status = JobStatus.COMPLETED
            # Track whether result had video items (for audio extraction button)
            job.has_video = any(r.get('type') == 'video' for r in media_records)

            # 5. Cache to DB (skip MediaCache when file_id is empty, e.g. MTProto archive copy_message entries)
            async with get_db_session() as session:
                total_size = sum(it.file_size for it in result.items)
                first_file_id = media_records[0].get('file_id') if media_records else None
                audio_file_id = next((m['file_id'] for m in media_records if m.get('type') == 'audio'), None)

                if cache_key and first_file_id:
                    ttl_sec = settings.STORY_CACHE_TTL_SECONDS if result.content_type == 'story' else settings.CACHE_TTL_SECONDS
                    cache_content_type = 'document' if getattr(job, 'send_as_file', False) else result.content_type
                    await crud.save_media_cache(
                        session=session,
                        cache_key=cache_key,
                        content_type=cache_content_type,
                        media_data=media_records,
                        caption=result.caption,
                        audio_file_id=audio_file_id,
                        ttl_seconds=ttl_sec
                    )
                await crud.update_download_status(
                    session=session,
                    download_id=job.download_db_id,
                    status="COMPLETED",
                    file_id=first_file_id,
                    file_size=total_size,
                    caption=result.caption
                )
                if job.is_group:
                    await crud.increment_group_download(session, job.chat_id)

            await self._notify_completed(job)

        except TelegramBadRequest as e:
            err_str = str(e)
            logger.error(f"TelegramBadRequest for job {job.job_id}: {e}", exc_info=True)
            if any(kw in err_str.lower() for kw in ("too large", "entity too large", "too big")):
                fail_msg = (
                    "❌ **حجم این ویدیو/فایل از سقف ۵۰ مگابایت تلگرام بیشتر است.**\n\n"
                    "💡 مدیر ربات می‌تواند از `/admin → 🗄 کانال‌های آرشیو → 🚀 API و سقف ۲ گیگ` "
                    "فشرده‌سازی خودکار را روشن کند یا Local Bot API Server (تا ۲ گیگابایت) را فعال نماید."
                )
            else:
                fail_msg = f"خطای سرور تلگرام در ارسال فایل: {err_str[:120]}"
            await self._handle_job_failure(job, fail_msg)
        except Exception as e:
            logger.error(f"Failed to send media for job {job.job_id}: {e}", exc_info=True)
            await self._handle_job_failure(job, "خطا در آپلود و ارسال فایل به تلگرام رخ داد.")
        finally:
            if is_primary_downloader and cache_key:
                async with self._locks_mutex:
                    evt = self._downloading_locks.pop(cache_key, None)
                    if evt:
                        evt.set()
            if result:
                result.cleanup()

    def _build_media_keyboard(
        self,
        job: DownloadJob,
        has_audio: bool = False,
        has_caption: bool = False,
        is_file: bool = False,
        target_shortcode: Optional[str] = None
    ) -> Optional[InlineKeyboardMarkup]:
        # In groups, respect per-group show_buttons / clean_mode settings (no cluttered share buttons!)
        if getattr(job, 'is_group', False) and not getattr(job, 'show_buttons', False):
            return None

        rows = []
        if has_audio:
            rows.append([
                ikb_btn(
                    text="🎵 دریافت صدای ویدیو (MP3)",
                    callback_data=f"get_audio:{job.download_db_id or target_shortcode or job.shortcode or job.job_id}",
                    style="primary"
                )
            ])

        action_row = []
        if has_caption:
            action_row.append(
                ikb_btn(
                    text="📝 کپی کپشن",
                    callback_data=f"get_caption:{job.download_db_id}"
                )
            )
        if not is_file:
            action_row.append(
                ikb_btn(
                    text="📁 کیفیت اصلی (فایل)",
                    callback_data=f"send_as_doc:{job.download_db_id}"
                )
            )
        if action_row:
            rows.append(action_row)

        if job.content_type == 'profile' and job.shortcode and account_pool.has_connected_account():
            rows.append([
                ikb_btn(
                    text="📸 استوری‌های فعال",
                    callback_data=f"get_stories:{job.shortcode}",
                    style="primary"
                ),
                ikb_btn(
                    text="🌟 هایلایت‌ها",
                    callback_data=f"show_hl:{job.shortcode}",
                    style="primary"
                )
            ])
            rows.append([
                ikb_btn(
                    text="👀 استوریچک پیج",
                    callback_data=f"monitor_page:{job.shortcode}",
                    style="success"
                )
            ])

        # Smart Share / Referral Link Button (private chats only)
        bot_username = settings.BOT_USERNAME
        if bot_username and not getattr(job, 'is_group', False):
            ref_link = f"https://t.me/{bot_username}?start=ref_{job.user_id}"
            share_text = "دانلود هوشمند و رایگان از اینستاگرام، تیک‌تاک، اسپاتیفای، پینترست، ساندکلود و ردیت با ربات دانلودچی 🚀"
            share_url = f"https://t.me/share/url?url={ref_link}&text={urllib.parse.quote(share_text)}"
            rows.append([
                ikb_btn(
                    text="🚀 اشتراک‌گذاری با دوستان",
                    url=share_url,
                    style="success"
                )
            ])

        return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None

    async def _send_cached_media(self, job: DownloadJob, cached) -> bool:
        """Delivers media using previously saved Telegram file_ids."""
        if not self.bot:
            return False
        try:
            media_items = json.loads(cached.media_data_json)
            has_caption = bool(cached.caption and cached.caption.strip())
            include_cap = getattr(job, 'include_caption', True)
            caption = _format_caption(cached.caption) if include_cap else ""
            fmt = getattr(job, 'media_format', 'video')
            send_as_file = getattr(job, 'send_as_file', False)

            # Standalone audio item (Spotify, SoundCloud, inline music)
            if job.content_type in ('spotify', 'soundcloud', 'music') or (len(media_items) == 1 and media_items[0].get('type') == 'audio'):
                it = media_items[0]
                f_id = it.get('file_id') or cached.audio_file_id
                if f_id:
                    kb = self._build_media_keyboard(job, has_audio=False, has_caption=False, is_file=True, target_shortcode=job.shortcode)
                    await self.bot.send_audio(
                        chat_id=job.chat_id,
                        audio=f_id,
                        title=brand_title(it.get('title') or "Music Audio"),
                        performer=it.get('performer') or _audio_performer(),
                        caption=caption,
                        reply_markup=kb,
                        parse_mode=None
                    )
                    return True
                return False

            # Filter based on format choice
            if fmt == 'audio':
                audio_f_id = cached.audio_file_id or next((m.get('file_id') for m in media_items if m.get('type') == 'audio'), None)
                if audio_f_id:
                    await self.bot.send_audio(
                        chat_id=job.chat_id,
                        audio=audio_f_id,
                        title=brand_title("صدای ویدیو"),
                        performer=_audio_performer(),
                        caption=caption,
                        parse_mode=None
                    )
                    return True
                return False  # No audio cached → redownload to extract

            if fmt == 'both' and not (cached.audio_file_id or any(m.get('type') == 'audio' for m in media_items)):
                return False  # Both requested but audio not cached → redownload to get audio

            video_items = [
                m for m in media_items
                if m.get('type') in ('video', 'photo', 'document') and m.get('file_id')
            ]
            if not video_items:
                return False

            if len(video_items) > 1:
                CHUNK_SIZE = 10
                for chunk_start in range(0, len(video_items), CHUNK_SIZE):
                    chunk = video_items[chunk_start:chunk_start + CHUNK_SIZE]
                    media_group = []
                    for idx, it in enumerate(chunk):
                        f_id = it.get('file_id')
                        c = caption if (chunk_start == 0 and idx == 0) else ""
                        if send_as_file or it.get('type') == 'document':
                            media_group.append(InputMediaDocument(media=f_id, caption=c, parse_mode=None))
                        elif it.get('type') == 'video':
                            media_group.append(InputMediaVideo(media=f_id, caption=c, parse_mode=None))
                        else:
                            media_group.append(InputMediaPhoto(media=f_id, caption=c, parse_mode=None))
                    await self.bot.send_media_group(chat_id=job.chat_id, media=media_group)

                follow_kb = self._build_media_keyboard(job, has_caption=has_caption, is_file=send_as_file, target_shortcode=job.shortcode)
                if follow_kb:
                    await self.bot.send_message(
                        chat_id=job.chat_id,
                        text="✨ گزینه‌های بیشتر برای این محتوا:",
                        reply_markup=follow_kb
                    )
            elif len(video_items) == 1:
                it = video_items[0]
                f_id = it.get('file_id')
                is_doc = send_as_file or (it.get('type') == 'document')
                has_audio = bool(fmt == 'video' and it.get('type') == 'video')
                kb = self._build_media_keyboard(job, has_audio=has_audio, has_caption=has_caption, is_file=is_doc, target_shortcode=job.shortcode)

                if is_doc:
                    await self.bot.send_document(chat_id=job.chat_id, document=f_id, caption=caption, reply_markup=kb, parse_mode=None)
                elif it.get('type') == 'video':
                    await self.bot.send_video(chat_id=job.chat_id, video=f_id, caption=caption, reply_markup=kb, supports_streaming=True, parse_mode=None)
                else:
                    await self.bot.send_photo(chat_id=job.chat_id, photo=f_id, caption=caption, reply_markup=kb, parse_mode=None)

                # "both" → also send audio
                audio_f_id = cached.audio_file_id or next((m.get('file_id') for m in media_items if m.get('type') == 'audio'), None)
                if fmt == 'both' and audio_f_id:
                    await self.bot.send_audio(
                        chat_id=job.chat_id,
                        audio=audio_f_id,
                        title=brand_title("Instagram Audio"),
                        performer=_audio_performer(),
                        parse_mode=None
                    )
            return True
        except Exception as e:
            logger.warning(f"Cached delivery failed, will redownload: {e}")
            return False

    async def _send_downloaded_result(self, job: DownloadJob, result: DownloadResult) -> List[Dict]:
        """Uploads fresh files to Telegram, respects job.media_format, send_as_file, and include_caption."""
        if not self.bot:
            return []

        has_caption = bool(result.caption and result.caption.strip())
        include_cap = getattr(job, 'include_caption', True)
        caption = _format_caption(result.caption) if include_cap else ""
        media_records: List[Dict] = []
        fmt = getattr(job, 'media_format', 'video')  # "video" | "audio" | "both"
        send_as_file = getattr(job, 'send_as_file', False)

        # ── Multi-item (Carousel / Stories / Highlights) — chunk into batches of 10 ──────
        if len(result.items) > 1:
            all_items = result.items
            CHUNK_SIZE = 10
            for chunk_start in range(0, len(all_items), CHUNK_SIZE):
                chunk = all_items[chunk_start:chunk_start + CHUNK_SIZE]
                media_group = []
                for idx, it in enumerate(chunk):
                    cap = caption if (chunk_start == 0 and idx == 0) else ""
                    f = FSInputFile(it.file_path, filename=brand_filename(it.file_name))
                    if send_as_file:
                        media_group.append(InputMediaDocument(media=f, caption=cap, parse_mode=None, disable_content_type_detection=True))
                    elif it.media_type == 'video':
                        media_group.append(InputMediaVideo(media=f, caption=cap, parse_mode=None))
                    else:
                        media_group.append(InputMediaPhoto(media=f, caption=cap, parse_mode=None))

                sent_msgs = await self.bot.send_media_group(chat_id=job.chat_id, media=media_group)
                for it, msg in zip(chunk, sent_msgs):
                    f_id = (msg.document.file_id if msg.document
                            else (msg.video.file_id if msg.video 
                            else (msg.photo[-1].file_id if msg.photo else "")))
                    media_records.append({'type': 'document' if send_as_file else it.media_type, 'file_id': f_id,
                                          'file_name': it.file_name, 'file_size': it.file_size})

            follow_kb = self._build_media_keyboard(job, has_caption=has_caption, is_file=send_as_file, target_shortcode=job.shortcode)
            if follow_kb:
                await self.bot.send_message(
                    chat_id=job.chat_id,
                    text="✨ گزینه‌های بیشتر برای این محتوا:",
                    reply_markup=follow_kb
                )
            return media_records

        # ── Single item ────────────────────────────────────────────────────
        if len(result.items) != 1:
            return media_records

        it = result.items[0]

        async def get_audio():
            if it.audio_path and it.audio_path.exists():
                return it.audio_path
            if it.media_type == 'video':
                return await extract_audio_from_video(it.file_path)
            return None

        # Standalone Audio item (e.g. Spotify track)
        if it.media_type == 'audio':
            audio_file = FSInputFile(it.file_path, filename=brand_filename(it.file_name))
            thumb_file = (
                FSInputFile(it.thumbnail_path, filename="cover.jpg")
                if it.thumbnail_path and it.thumbnail_path.exists()
                else None
            )
            kb = self._build_media_keyboard(job, has_audio=False, has_caption=False, is_file=True, target_shortcode=job.shortcode)
            msg = await self.bot.send_audio(
                chat_id=job.chat_id,
                audio=audio_file,
                title=brand_title(it.title or it.file_path.stem),
                performer=it.performer or _audio_performer(),
                duration=int(round(float(it.duration))) if it.duration is not None else None,
                thumbnail=thumb_file,
                caption=caption,
                reply_markup=kb,
                parse_mode=None
            )
            media_records.append({
                'type': 'audio',
                'file_id': msg.audio.file_id if msg.audio else "",
                'file_name': it.file_name,
                'file_size': it.file_size,
                'title': it.title,
                'performer': it.performer,
            })
            return media_records

        # Audio-only (extract from video)
        if fmt == 'audio':
            if it.media_type != 'video':
                raise RuntimeError("این محتوا ویدیو نیست و صدای قابل استخراج ندارد.")
            audio_path = await get_audio()
            if not audio_path or not audio_path.exists():
                raise RuntimeError("استخراج صدا ممکن نشد.")
            audio_name = brand_filename(f"{it.file_path.stem}.mp3")
            audio_file = FSInputFile(audio_path, filename=audio_name)
            msg = await self.bot.send_audio(
                chat_id=job.chat_id,
                audio=audio_file,
                title=brand_title("صدای ویدیو"),
                performer=_audio_performer(),
                caption=caption,
                parse_mode=None
            )
            media_records.append({'type': 'audio', 'file_id': msg.audio.file_id,
                                   'file_name': audio_name,
                                   'file_size': audio_path.stat().st_size})
            return media_records

        # Send as Document (Quality 100% original, uncompressed)
        if send_as_file:
            doc_file = FSInputFile(it.file_path, filename=brand_filename(it.file_name))
            kb = self._build_media_keyboard(job, has_audio=(it.media_type == 'video'), has_caption=has_caption, is_file=True, target_shortcode=job.shortcode)
            msg = await self.bot.send_document(
                chat_id=job.chat_id,
                document=doc_file,
                caption=caption,
                reply_markup=kb,
                parse_mode=None,
                disable_content_type_detection=True
            )
            f_id = (msg.document.file_id if msg.document
                    else (msg.video.file_id if msg.video
                    else (msg.photo[-1].file_id if msg.photo else "")))
            media_records.append({
                'type': 'document',
                'file_id': f_id,
                'file_name': it.file_name,
                'file_size': it.file_size
            })
            return media_records

        # Video or Both
        if it.media_type == 'video':
            video_file = FSInputFile(it.file_path, filename=brand_filename(it.file_name))
            kb = self._build_media_keyboard(job, has_audio=True, has_caption=has_caption, is_file=False, target_shortcode=job.shortcode)
            msg = await self.bot.send_video(
                chat_id=job.chat_id,
                video=video_file,
                caption=caption,
                width=int(it.width) if it.width else None,
                height=int(it.height) if it.height else None,
                duration=int(round(float(it.duration))) if it.duration is not None else None,
                supports_streaming=True,
                reply_markup=kb,
                parse_mode=None
            )
            media_records.append({
                'type': 'video',
                'file_id': msg.video.file_id,
                'file_name': it.file_name,
                'file_size': it.file_size
            })

            if fmt == 'both':
                try:
                    audio_path = await get_audio()
                    if audio_path and audio_path.exists():
                        audio_name = brand_filename(f"{it.file_path.stem}.mp3")
                        audio_file = FSInputFile(audio_path, filename=audio_name)
                        audio_msg = await self.bot.send_audio(
                            chat_id=job.chat_id,
                            audio=audio_file,
                            title=brand_title("Instagram Audio"),
                            performer=_audio_performer(),
                            parse_mode=None
                        )
                        media_records.append({
                            'type': 'audio',
                            'file_id': audio_msg.audio.file_id,
                            'file_name': audio_name,
                            'file_size': audio_path.stat().st_size
                        })
                except Exception as e:
                    logger.warning(f"Failed to extract/send audio for both mode on {job.job_id}: {e}")

            return media_records

        else:
            # Photo
            photo_file = FSInputFile(it.file_path, filename=brand_filename(it.file_name))
            kb = self._build_media_keyboard(job, has_audio=False, has_caption=has_caption, is_file=False, target_shortcode=job.shortcode)

            msg = await self.bot.send_photo(
                chat_id=job.chat_id,
                photo=photo_file,
                caption=caption,
                reply_markup=kb,
                parse_mode=None
            )
            media_records.append({
                'type': 'photo',
                'file_id': msg.photo[-1].file_id,
                'file_name': it.file_name,
                'file_size': it.file_size
            })

        return media_records


    async def _update_job_status(self, job: DownloadJob, text: str):
        if not self.bot or not job.status_message_id:
            return
        try:
            await self.bot.edit_message_text(
                chat_id=job.chat_id,
                message_id=job.status_message_id,
                text=text,
                parse_mode=None
            )
        except Exception as e:
            logger.warning(f"Failed to update job status message: {e}")

    async def _notify_completed(self, job: DownloadJob):
        """Declutters chat by removing the temporary loading status message once media is delivered."""
        if not self.bot or not job.status_message_id:
            return
        try:
            await self.bot.delete_message(
                chat_id=job.chat_id,
                message_id=job.status_message_id
            )
            return
        except Exception:
            pass

        complete_text = "✅ فایل با کیفیت اصلی ارسال شد." if getattr(job, 'send_as_file', False) else "✅ دانلود شما با موفقیت ارسال شد."
        try:
            await self.bot.edit_message_text(
                chat_id=job.chat_id,
                message_id=job.status_message_id,
                text=complete_text,
                parse_mode=None
            )
        except Exception as e:
            logger.warning(f"Failed to update completed message: {e}")


    async def _handle_job_failure(self, job: DownloadJob, error_text: str):
        job.status = JobStatus.FAILED
        job.error_message = error_text

        async with get_db_session() as session:
            await crud.update_download_status(
                session=session,
                download_id=job.download_db_id,
                status="FAILED",
                error_message=error_text
            )
            # Refund quota when download fails so user loses nothing
            refund_amount = getattr(job, 'quota_cost', 1)
            await crud.refund_download_quota(session, job.user_id, amount=refund_amount)

        if self.bot:
            try:
                specific_keywords = (
                    "پروفایل", "کوکی", "اکانت", "صدا", "محدود", "استوری",
                    "هایلایت", "خصوصی", "یافت نشد", "حجم", "زمان دانلود",
                    "اسپاتیفای", "تک‌آهنگ", "آهنگ", "تیک‌تاک", "پینترست",
                    "ساندکلود", "ردیت", "نامعتبر", "غیرفعال"
                )
                if error_text and any(kw in error_text for kw in specific_keywords):
                    clean_err = strip_md(error_text)
                    fail_msg = f"❌ {clean_err}\n\n💰 سهمیه شما کسر نشد (برگشت داده شد)."
                else:
                    fail_msg = (
                        "❌ دانلود انجام نشد.\n\n"
                        "دلایل احتمالی:\n"
                        "• لینک نامعتبر یا اشتباه است.\n"
                        "• پیج مورد نظر خصوصی (Private) است.\n"
                        "• محتوا حذف شده یا سرور منبع موقتاً پاسخ نمی‌دهد.\n\n"
                        "💰 سهمیه شما کسر نشد (برگشت داده شد)."
                    )
                if job.status_message_id:
                    await self.bot.edit_message_text(
                        chat_id=job.chat_id,
                        message_id=job.status_message_id,
                        text=fail_msg,
                        parse_mode=None
                    )
                elif not getattr(job, 'clean_mode', False):
                    await self.bot.send_message(
                        chat_id=job.chat_id,
                        text=fail_msg,
                        parse_mode=None
                    )
            except Exception as e:
                logger.warning(f"Failed to send/edit failure message: {e}")


queue_manager = DownloadQueueManager()
