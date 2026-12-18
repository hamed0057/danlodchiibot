import asyncio
import datetime
import logging
from typing import Optional, Dict, Any

from aiogram import Bot
from bot.config import settings
from bot.database.session import get_db_session
from bot.database import crud
from bot.downloader.account_pool import account_pool

logger = logging.getLogger(__name__)


class DailyReportService:
    """
    Background service that compiles and sends a daily summary report
    to administrators every midnight (24:00).
    Also supports manual on-demand triggers.
    """
    def __init__(self):
        self.bot: Optional[Bot] = None
        self._running: bool = False
        self._task: Optional[asyncio.Task] = None

    def start(self, bot: Bot):
        if self._running:
            return
        self.bot = bot
        self._running = True
        self._task = asyncio.create_task(self._run_loop(bot))
        logger.info("DailyReportService started (scheduled at 24:00 daily).")

    async def stop(self):
        self._running = False
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        logger.info("DailyReportService stopped.")

    async def _run_loop(self, bot: Bot):
        # Short stabilization delay on initial boot
        await asyncio.sleep(20)

        while self._running:
            try:
                now = datetime.datetime.now()
                # Next midnight (00:00:00 tomorrow)
                tomorrow = now.date() + datetime.timedelta(days=1)
                next_midnight = datetime.datetime.combine(tomorrow, datetime.time.min)
                sleep_seconds = max(1.0, (next_midnight - now).total_seconds())

                logger.info(
                    f"DailyReportService: Next report scheduled at {next_midnight.strftime('%Y-%m-%d %H:%M:%S')} "
                    f"(in {sleep_seconds / 3600:.2f} hours)."
                )

                await asyncio.sleep(sleep_seconds)
                if not self._running:
                    break

                # Send report for the concluding day
                report_date = now.date()
                await self.send_daily_report(bot=bot, target_date=report_date)

                # Extra sleep so we don't immediately re-trigger in the same second
                await asyncio.sleep(5)

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Error in DailyReportService loop: {e}", exc_info=True)
                await asyncio.sleep(60)

    async def send_daily_report(
        self,
        bot: Optional[Bot] = None,
        target_date: Optional[datetime.date] = None,
        target_chat_id: Optional[int] = None
    ) -> bool:
        """
        Compiles stats for the specified date (or today) and delivers to target chat or all admins.
        """
        target_bot = bot or self.bot
        if not target_bot:
            logger.warning("DailyReportService: No Bot instance available to send report.")
            return False

        try:
            async with get_db_session() as session:
                stats = await crud.get_daily_summary_stats(session, target_date=target_date)

            acc_summary = account_pool.get_status_summary()

            # Format total bandwidth
            total_bytes = stats.get("total_bytes", 0)
            size_mb = total_bytes / (1024 * 1024)
            if size_mb >= 1024:
                size_str = f"{size_mb / 1024:.2f} GB"
            else:
                size_str = f"{size_mb:.1f} MB"

            counts = stats.get("content_counts", {})
            reels_cnt = counts.get("reel", 0)
            posts_cnt = counts.get("post", 0) + counts.get("carousel", 0)
            story_cnt = counts.get("story", 0)
            highlight_cnt = counts.get("highlight", 0)
            profile_cnt = counts.get("profile", 0)
            audio_cnt = counts.get("audio", 0)

            top_persian = stats.get("top_persian", "نامشخص")
            top_count = stats.get("top_content_count", 0)
            top_text = f"**{top_persian}** ({top_count} بار)" if top_count > 0 else "ثبت نشده"

            text = (
                "📊 **خلاصه گزارش آماری روزانه ربات دانلودچی**\n"
                f"📅 تاریخ گزارش: `{stats['date_str']}`\n"
                f"⏱ زمان تولید: `{datetime.datetime.now().strftime('%H:%M:%S')}`\n"
                "──────────────────────\n"
                "👥 **آمار اعضا و کاربران:**\n"
                f"• اعضای جدید امروز: **+{stats['new_users']} نفر**\n"
                f"• کاربران فعال امروز: **{stats['active_users']} نفر**\n\n"
                "📥 **آمار دانلودها و درخواست‌ها:**\n"
                f"• کل درخواست‌های ثبت‌شده: **{stats['total_downloads']}**\n"
                f"• ✅ دانلودهای موفق: **{stats['success_downloads']}**\n"
                f"• ❌ خطاهای اینستاگرام/ناموفق: **{stats['failed_downloads']}**\n"
                f"• 🏆 پردانلودترین نوع محتوا: {top_text}\n\n"
                "📋 **تفکیک محتواهای دانلود شده امروز:**\n"
                f"• 🎬 ریلز (Reels): **{reels_cnt}**\n"
                f"• 🖼 پست و عکس: **{posts_cnt}**\n"
                f"• 📸 استوری‌ها: **{story_cnt}**\n"
                f"• 🌟 هایلایت‌ها: **{highlight_cnt}**\n"
                f"• 👤 تصاویر پروفایل: **{profile_cnt}**\n"
                f"• 🎵 فایل‌های صوتی: **{audio_cnt}**\n"
                f"• 💾 کل حجم پردازش‌شده: **{size_str}**\n\n"
                "🍪 **سلامت استخر اکانت‌های اینستاگرام:**\n"
                f"• کل کوکی‌های فعال: **{acc_summary['total_accounts']} اکانت**\n"
                f"• 🟢 کاملاً سالم و آزاد: **{acc_summary['healthy_accounts']}**\n"
                f"• ⏳ در استراحت (ریت‌لیمیت ساعتی): **{acc_summary['cooldown_accounts']}**\n"
                f"• 🔴 غیرفعال / نیازمند لاگین: **{acc_summary['disabled_accounts']}**\n"
                "──────────────────────\n"
                "💡 این گزارش به صورت خودکار هر شب رأس ساعت ۲۴:۰۰ به ادمین‌ها ارسال می‌شود."
            )

            # Send destination
            recipients = [target_chat_id] if target_chat_id else settings.admin_id_list
            for admin_id in recipients:
                try:
                    await target_bot.send_message(chat_id=admin_id, text=text, parse_mode=None)
                except Exception as e:
                    logger.warning(f"DailyReportService: Could not send report to {admin_id}: {e}")

            return True

        except Exception as e:
            logger.error(f"Failed to generate daily report: {e}", exc_info=True)
            return False


daily_report_service = DailyReportService()
