import asyncio
import json
import logging
import random
from typing import Optional, List, Dict, Any
from aiogram import Bot
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.exceptions import TelegramForbiddenError, TelegramAPIError

from bot.config import settings
from bot.database.session import get_db_session
from bot.database import crud
from bot.downloader.instagram import downloader
from bot.downloader.account_pool import account_pool
from bot.utils.telegram_helpers import safe_send, safe_md

logger = logging.getLogger(__name__)

class StoryMonitorService:
    def __init__(self):
        self.bot: Optional[Bot] = None
        self._running: bool = False
        self._task: Optional[asyncio.Task] = None
        self.downloader = downloader
        self.latest_new_stories: Dict[str, List[str]] = {}

    def get_latest_new_stories(self, target_username: str) -> List[str]:
        return self.latest_new_stories.get(target_username.lower().strip().lstrip('@'), [])

    def start(self, bot: Bot):
        """Starts the background story monitoring task."""
        if self._running:
            return
        self.bot = bot
        self._running = True
        self._task = asyncio.create_task(self._monitor_loop())
        logger.info("Story Monitor Service started.")

    async def stop(self):
        """Stops the story monitoring task."""
        self._running = False
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        logger.info("Story Monitor Service stopped.")

    async def _monitor_loop(self):
        """Main loop that executes story checks at configured intervals."""
        # Initial wait on startup to let bot finish initial connection
        await asyncio.sleep(15)

        while self._running:
            try:
                await self.check_all_monitors()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Error in story monitor loop: {e}", exc_info=True)

            interval = getattr(settings, "STORY_MONITOR_INTERVAL_SECONDS", 600)
            await asyncio.sleep(interval)

    async def check_all_monitors(self):
        """Queries unique targets and notifies subscribers if new stories appear."""
        if not account_pool.has_connected_account():
            logger.debug("StoryMonitorService: skipping check cycle (no connected Instagram cookie account).")
            return

        async with get_db_session() as session:
            target_subscribers = await crud.get_all_active_monitored_targets(session)

        if not target_subscribers:
            return

        logger.info(f"Checking stories for {len(target_subscribers)} monitored target(s)...")

        for target_username, user_ids in target_subscribers.items():
            if not self._running:
                break

            # Anti-ban human-like jitter between requests
            jitter = random.uniform(settings.ANTI_BAN_MIN_JITTER, settings.ANTI_BAN_MAX_JITTER)
            await asyncio.sleep(jitter)

            try:
                current_story_ids = await self.downloader.get_user_active_story_ids(target_username)
            except Exception as e:
                logger.warning(f"Error checking stories for @{target_username}: {e}")
                continue

            if not current_story_ids:
                continue

            # Check existing recorded story IDs
            async with get_db_session() as session:
                monitors = await crud.get_user_active_monitors(session, user_ids[0])
                # Find matching target
                target_mon = next((m for m in monitors if m.target_username.lower() == target_username.lower()), None)
                old_ids = []
                is_uninitialized = False
                if target_mon:
                    if target_mon.last_story_ids is None:
                        is_uninitialized = True
                    else:
                        try:
                            old_ids = json.loads(target_mon.last_story_ids)
                        except Exception:
                            old_ids = []

                # Check if there are newly added stories
                new_ids = [s for s in current_story_ids if s not in old_ids]

                # Update database records
                await crud.update_monitor_stories(session, target_username, current_story_ids)

            # If brand new stories found (and this wasn't an uninitialized legacy baseline check)
            if new_ids and not is_uninitialized:
                self.latest_new_stories[target_username.lower().strip().lstrip('@')] = new_ids
                logger.info(f"Detected {len(new_ids)} new story(s) for @{target_username}! Notifying {len(user_ids)} user(s).")
                await self._notify_subscribers(target_username, len(new_ids), user_ids)
            elif is_uninitialized:
                logger.info(f"Initialized baseline story tracker for @{target_username} ({len(current_story_ids)} active stories).")

    async def _notify_subscribers(self, target_username: str, new_count: int, user_ids: list):
        if not self.bot:
            return

        new_label = "📸 مشاهده فقط استوری جدید" if new_count == 1 else f"📸 مشاهده فقط {new_count} استوری جدید"
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=new_label,
                    callback_data=f"get_new_stories:{target_username}"
                )
            ],
            [
                InlineKeyboardButton(
                    text="📂 مشاهده تمام استوری‌های فعال",
                    callback_data=f"get_stories:{target_username}"
                )
            ],
            [
                InlineKeyboardButton(
                    text=f"❌ حذف @{target_username} از استوریچک",
                    callback_data=f"unmonitor:{target_username}"
                )
            ]
        ])

        msg_text = (
            f"👀 **استوری جدید منتشر شد!**\n\n"
            f"پیج **@{safe_md(target_username)}** دقایقی پیش {new_count} استوری جدید گذاشت.\n\n"
            "برای مشاهده و دانلود، یکی از گزینه‌های زیر را لمس کنید:"
        )

        for uid in user_ids:
            try:
                await safe_send(
                    self.bot,
                    chat_id=uid,
                    text=msg_text,
                    reply_markup=kb
                )
            except TelegramForbiddenError:
                logger.info(f"User {uid} blocked bot, cannot send story alert.")
            except TelegramAPIError as e:
                logger.warning(f"Failed to send story alert to {uid}: {e}")

story_monitor_service = StoryMonitorService()
