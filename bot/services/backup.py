import asyncio
from contextlib import closing
import json
import logging
import os
import shutil
import sqlite3
import time
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from aiogram import Bot
from aiogram.types import FSInputFile
from bot.config import settings
from bot.downloader.account_pool import account_pool

logger = logging.getLogger(__name__)

BACKUP_DIR = settings.DATA_DIR / "backups"


def ensure_backup_dir() -> Path:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    return BACKUP_DIR


def _get_sqlite_db_path() -> Path:
    """Resolves the active SQLite database file path from DATABASE_URL (fallback: data/bot.db)."""
    raw = (settings.DATABASE_URL or "").strip()
    if ":///" in raw:
        path_part = raw.split(":///", 1)[1].split("?", 1)[0]
        if path_part and path_part != ":memory:":
            return Path(path_part)
    return settings.DATA_DIR / "bot.db"


def create_backup_zip(output_path: Optional[Path] = None) -> Path:
    """
    Creates a full ZIP archive containing the SQLite database (using safe online backup)
    and all account cookies, plus a metadata summary.
    """
    ensure_backup_dir()
    timestamp_str = datetime.now().strftime("%Y%m%d_%H%M%S")
    if not output_path:
        output_path = BACKUP_DIR / f"bot_backup_{timestamp_str}.zip"

    temp_extract_dir = BACKUP_DIR / f"temp_{timestamp_str}"
    temp_extract_dir.mkdir(parents=True, exist_ok=True)

    try:
        # 1. Online SQLite Backup to prevent locks or corrupted data
        db_path = _get_sqlite_db_path()
        temp_db_path = temp_extract_dir / "bot.db"
        if db_path.exists():
            with closing(sqlite3.connect(str(db_path))) as src_conn:
                with closing(sqlite3.connect(str(temp_db_path))) as dst_conn:
                    src_conn.backup(dst_conn)
            db_size = temp_db_path.stat().st_size
        else:
            db_size = 0

        # 2. Copy cookies
        cookies_dir = settings.COOKIES_DIR
        temp_cookies_dir = temp_extract_dir / "cookies"
        temp_cookies_dir.mkdir(parents=True, exist_ok=True)
        cookie_count = 0
        if cookies_dir.exists():
            for f in cookies_dir.iterdir():
                if f.is_file():
                    shutil.copy2(f, temp_cookies_dir / f.name)
                    cookie_count += 1

        # 3. Create metadata
        metadata: Dict[str, Any] = {
            "created_at": datetime.now().isoformat(),
            "timestamp": timestamp_str,
            "db_size_bytes": db_size,
            "cookie_count": cookie_count,
            "version": "1.0",
        }
        meta_file = temp_extract_dir / "metadata.json"
        with open(meta_file, "w", encoding="utf-8") as mf:
            json.dump(metadata, mf, indent=2, ensure_ascii=False)

        # 4. Pack into ZIP archive
        with zipfile.ZipFile(output_path, "w", zipfile.ZIP_DEFLATED) as zf:
            if temp_db_path.exists():
                zf.write(temp_db_path, arcname="bot.db")
            zf.write(meta_file, arcname="metadata.json")
            for c_file in temp_cookies_dir.iterdir():
                if c_file.is_file():
                    zf.write(c_file, arcname=f"cookies/{c_file.name}")

        logger.info(f"Backup zip successfully created at {output_path} (size: {output_path.stat().st_size} bytes)")
        return output_path

    finally:
        # Cleanup temporary files
        shutil.rmtree(temp_extract_dir, ignore_errors=True)


def restore_backup_zip(zip_path: Path) -> Tuple[bool, str]:
    """
    Restores bot database and cookies from a ZIP archive.
    Creates a safety rollback copy before applying changes.
    """
    if not zip_path.exists():
        return False, "فایل بکاپ یافت نشد."

    timestamp_str = datetime.now().strftime("%Y%m%d_%H%M%S")
    temp_dir = BACKUP_DIR / f"restore_temp_{timestamp_str}"
    temp_dir.mkdir(parents=True, exist_ok=True)

    try:
        # 1. Unpack & Validate
        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(temp_dir)

        restored_db = temp_dir / "bot.db"
        if not restored_db.exists():
            return False, "فایل دیتابیس (bot.db) داخل آرشیو بکاپ یافت نشد! فایل نامعتبر است."

        # Quick test on the extracted SQLite db
        try:
            with closing(sqlite3.connect(str(restored_db))) as test_conn:
                cursor = test_conn.cursor()
                cursor.execute("SELECT name FROM sqlite_master WHERE type='table';")
                tables = [row[0] for row in cursor.fetchall()]
                if "users" not in tables:
                    return False, "پایگاه داده استخراج‌شده فاقد جدول کاربران (users) است و ساختار معتبری ندارد."
        except Exception as e:
            return False, f"خطا در خواندن فایل دیتابیس استخراج‌شده: {e}"

        # 2. Make rollback backup of current state (WAL-safe online backup!)
        live_db = _get_sqlite_db_path()
        if live_db.exists():
            rollback_db = BACKUP_DIR / f"rollback_db_{timestamp_str}.bak"
            with closing(sqlite3.connect(str(live_db))) as cur_conn:
                with closing(sqlite3.connect(str(rollback_db))) as rb_conn:
                    cur_conn.backup(rb_conn)

        # 3. Restore database safely via SQLite online backup (prevents stale WAL/SHM clobbering!)
        with closing(sqlite3.connect(str(restored_db))) as src_conn:
            with closing(sqlite3.connect(str(live_db))) as dst_conn:
                src_conn.backup(dst_conn)
                try:
                    dst_conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                except Exception:
                    pass

        # Re-sync archive channels cooldowns & Telegram API keys from restored system_settings
        restored_channels_count = 0
        try:
            with closing(sqlite3.connect(str(live_db))) as verify_conn:
                cur = verify_conn.cursor()
                cur.execute(
                    "SELECT key, value FROM system_settings WHERE key IN "
                    "('archive_primary_channel_id','archive_backup_channel_id','telegram_api_id','telegram_api_hash','local_bot_api_url')"
                )
                kv = dict(cur.fetchall())
                for ch_key in ("archive_primary_channel_id", "archive_backup_channel_id"):
                    if str(kv.get(ch_key) or "").strip():
                        restored_channels_count += 1
                from bot.services.archive import update_env_key, record_channel_success
                for ch_key in ("archive_primary_channel_id", "archive_backup_channel_id"):
                    raw_cid = str(kv.get(ch_key) or "").strip()
                    if raw_cid.lstrip("-").isdigit():
                        record_channel_success(int(raw_cid))
                env_map = {
                    "telegram_api_id": "TELEGRAM_API_ID",
                    "telegram_api_hash": "TELEGRAM_API_HASH",
                    "local_bot_api_url": "LOCAL_BOT_API_URL",
                }
                for db_k, env_k in env_map.items():
                    if db_k in kv:
                        val = str(kv[db_k] or "").strip()
                        if val:
                            update_env_key(env_k, val)
                            if env_k == "TELEGRAM_API_ID":
                                settings.TELEGRAM_API_ID = val
                            elif env_k == "TELEGRAM_API_HASH":
                                settings.TELEGRAM_API_HASH = val
                            elif env_k == "LOCAL_BOT_API_URL":
                                settings.LOCAL_BOT_API_URL = val
        except Exception as e:
            logger.debug(f"Post-restore settings sync skipped: {e}")

        # 4. Restore cookies if present
        restored_cookies_dir = temp_dir / "cookies"
        restored_cookie_count = 0
        if restored_cookies_dir.exists() and restored_cookies_dir.is_dir():
            target_cookies_dir = settings.COOKIES_DIR
            target_cookies_dir.mkdir(parents=True, exist_ok=True)
            for c_file in restored_cookies_dir.iterdir():
                if c_file.is_file():
                    shutil.copy2(c_file, target_cookies_dir / c_file.name)
                    restored_cookie_count += 1

            # Reload account pool with restored cookies
            account_pool.reload_accounts()

        return True, (
            "✅ **بازیابی نسخه پشتیبان با موفقیت کامل انجام شد!**\n\n"
            f"• پایگاه داده (bot.db) به‌صورت ایمن (WAL-safe) جایگزین و همگام‌سازی شد.\n"
            f"• کانال‌های آرشیو شناسایی‌شده: **{restored_channels_count} کانال**\n"
            f"• تعداد کوکی‌های بازگردانده شده: **{restored_cookie_count} اکانت**\n"
            "• اکانت‌های فعال مجدداً اسکن و آماده به کار شدند.\n"
            "💡 در صورت تغییر `LOCAL_BOT_API_URL` در بکاپ، یک‌بار ربات را ری‌استارت کنید."
        )

    except Exception as e:
        logger.error(f"Error during backup restore: {e}", exc_info=True)
        return False, f"خطای غیرمنتظره در حین بازیابی: {str(e)}"
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def cleanup_old_backups(keep_last: int = 7):
    """Deletes old backup zip files keeping only the most recent N files."""
    try:
        if not BACKUP_DIR.exists():
            return
        zips = sorted(BACKUP_DIR.glob("bot_backup_*.zip"), key=lambda f: f.stat().st_mtime, reverse=True)
        for old in zips[keep_last:]:
            try:
                old.unlink()
                logger.info(f"Removed old backup: {old.name}")
            except Exception:
                pass
    except Exception as e:
        logger.warning(f"Error cleaning old backups: {e}")


class AutoBackupService:
    def __init__(self):
        self._task: Optional[asyncio.Task] = None
        self.is_enabled: bool = True
        self.interval_seconds: int = 24 * 3600  # 24 hours
        self.last_backup_time: Optional[datetime] = None

    def start(self, bot: Bot):
        if not self._task or self._task.done():
            self._task = asyncio.create_task(self._run_loop(bot))
            logger.info("AutoBackupService started (24h schedule).")

    async def _run_loop(self, bot: Bot):
        # Wait 10 minutes on boot before the first daily backup so bot stabilizes
        await asyncio.sleep(600)
        while True:
            try:
                if self.is_enabled:
                    await self.trigger_backup_and_send(bot)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Error in AutoBackupService loop: {e}", exc_info=True)

            await asyncio.sleep(self.interval_seconds)

    async def trigger_backup_and_send(self, bot: Bot) -> Optional[Path]:
        """Creates backup zip and sends to all admins via Telegram."""
        try:
            zip_file = create_backup_zip()
            cleanup_old_backups(keep_last=7)
            self.last_backup_time = datetime.now()

            size_mb = zip_file.stat().st_size / (1024 * 1024)
            caption = (
                "📦 **پشتیبان‌گیری خودکار روزانه ربات (Auto-Backup)**\n\n"
                f"📅 تاریخ: `{self.last_backup_time.strftime('%Y-%m-%d %H:%M:%S')}`\n"
                f"💾 حجم فایل: `{size_mb:.2f} مگابایت`\n"
                f"🍪 کوکی‌های ذخیره شده: `{account_pool.total_count} اکانت`\n\n"
                "🛡️ این فایل شامل نسخه کامل پایگاه داده و تمام کوکی‌های فعال است. "
                "در صورت بروز هرگونه مشکل در سرور، با ارسال این فایل در بخش «بازیابی بکاپ»، ربات فوراً احیا می‌شود."
            )

            input_doc = FSInputFile(str(zip_file), filename=zip_file.name)
            for admin_id in settings.admin_id_list:
                try:
                    await bot.send_document(
                        chat_id=admin_id,
                        document=input_doc,
                        caption=caption
                    )
                except Exception as e:
                    logger.warning(f"Could not send auto-backup to admin {admin_id}: {e}")

            return zip_file
        except Exception as e:
            logger.error(f"trigger_backup_and_send failed: {e}", exc_info=True)
            return None


backup_service = AutoBackupService()
