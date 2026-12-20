import asyncio
import datetime
import logging
import shutil
import time
from pathlib import Path
from typing import Optional, Tuple

from aiogram import Bot
from bot.config import settings

logger = logging.getLogger(__name__)


def cleanup_downloads_dir(
    target_dir: Optional[Path] = None,
    max_age_seconds: int = 3600,
) -> Tuple[int, int]:
    """
    Removes stale temporary files/folders left inside data/downloads/ (e.g., after a crash or restart).
    Never touches items modified more recently than max_age_seconds.
    Returns (removed_entries_count, freed_bytes).
    """
    downloads_dir = target_dir or settings.DOWNLOADS_DIR
    if not downloads_dir.exists():
        return 0, 0

    now = time.time()
    removed = 0
    freed_bytes = 0

    for entry in list(downloads_dir.iterdir()):
        try:
            age = now - entry.stat().st_mtime
            if age < max_age_seconds:
                continue

            if entry.is_dir():
                size = 0
                for child in entry.rglob("*"):
                    try:
                        if child.is_file():
                            size += child.stat().st_size
                    except OSError:
                        pass
                shutil.rmtree(entry, ignore_errors=False)
                freed_bytes += size
                removed += 1
            elif entry.is_file():
                size = entry.stat().st_size
                entry.unlink(missing_ok=True)
                freed_bytes += size
                removed += 1
        except Exception as e:
            logger.debug(f"Cleanup skipped {entry.name}: {e}")

    return removed, freed_bytes


def get_downloads_dir_stats(target_dir: Optional[Path] = None) -> Tuple[int, int]:
    """Returns (entry_count, total_bytes) currently inside downloads directory."""
    downloads_dir = target_dir or settings.DOWNLOADS_DIR
    if not downloads_dir.exists():
        return 0, 0

    entries = 0
    total_bytes = 0
    for entry in downloads_dir.iterdir():
        try:
            entries += 1
            if entry.is_dir():
                for child in entry.rglob("*"):
                    if child.is_file():
                        total_bytes += child.stat().st_size
            elif entry.is_file():
                total_bytes += entry.stat().st_size
        except OSError:
            continue
    return entries, total_bytes


class CleanupService:
    """
    Background service that clears orphaned download folders/files on startup
    and periodically every 30 minutes to prevent disk exhaustion.
    """

    def __init__(self, interval_seconds: int = 1800, max_age_seconds: int = 3600):
        self.interval_seconds = interval_seconds
        self.max_age_seconds = max_age_seconds
        self._running = False
        self._task: Optional[asyncio.Task] = None
        self.last_run_at: Optional[datetime.datetime] = None
        self.last_removed_count: int = 0
        self.last_freed_bytes: int = 0

    def start(self, bot: Optional[Bot] = None):
        if self._running:
            return
        self._running = True
        # Clean leftovers older than 5 minutes immediately on boot (before any long downloads accumulate)
        self._task = asyncio.create_task(self._run_loop())
        logger.info(
            f"CleanupService started (interval={self.interval_seconds}s, max_age={self.max_age_seconds}s)."
        )

    async def stop(self):
        self._running = False
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        logger.info("CleanupService stopped.")

    async def run_once(self, max_age_seconds: Optional[int] = None) -> Tuple[int, int]:
        age = self.max_age_seconds if max_age_seconds is None else max_age_seconds
        loop = asyncio.get_running_loop()
        removed, freed = await loop.run_in_executor(
            None, lambda: cleanup_downloads_dir(max_age_seconds=age)
        )
        self.last_run_at = datetime.datetime.now()
        self.last_removed_count = removed
        self.last_freed_bytes = freed
        if removed > 0:
            logger.info(f"CleanupService removed {removed} stale item(s), freed {freed / (1024 * 1024):.2f} MB.")
        return removed, freed

    async def _run_loop(self):
        # Initial startup sweep (skip anything created in the last 5 minutes)
        try:
            await self.run_once(max_age_seconds=300)
        except Exception as e:
            logger.warning(f"Startup cleanup error: {e}")

        while self._running:
            try:
                await asyncio.sleep(self.interval_seconds)
                await self.run_once()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.warning(f"Periodic cleanup error: {e}")


cleanup_service = CleanupService()
