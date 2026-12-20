import asyncio
import logging
import sys

# Ensure UTF-8 output encoding for console logs on Windows
if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding='utf-8')
        sys.stderr.reconfigure(encoding='utf-8')
    except Exception:
        pass

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import ErrorEvent, BotCommand

from bot.config import settings
from bot.database.session import init_db
from bot.queue.manager import queue_manager

# Middlewares
from bot.middlewares.auth import AuthAndReferralMiddleware
from bot.middlewares.force_join import ForceJoinMiddleware
from bot.middlewares.rate_limit import RateLimitMiddleware

from bot.services.story_monitor import story_monitor_service
from bot.services.backup import backup_service
from bot.services.daily_report import daily_report_service
from bot.services.cleanup import cleanup_service
from bot.downloader.account_pool import account_pool

# Handlers
from bot.handlers import (
    start, download, history, support, inline, group, story_monitor, settings as user_settings_handler,
    admin_panel, admin_users, admin_groups,
    admin_broadcast, admin_settings, admin_support, admin_exemptions,
    admin_cookies, admin_backup, admin_downloads, admin_archive, admin_activity
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout)
    ]
)
logger = logging.getLogger("bot")

async def main():
    logger.info("Initializing Danlodchii Multi-Platform Downloader Bot...")

    # 0. Validate BOT_TOKEN before connecting to Telegram
    token = (settings.BOT_TOKEN or "").strip()
    if not token or token == "YOUR_BOT_TOKEN_HERE" or ":" not in token:
        logger.error(
            "❌ BOT_TOKEN is missing or invalid! Please set a valid Telegram Bot Token in your .env file "
            "(get one from @BotFather) and restart the bot."
        )
        sys.exit(1)

    # 1. Initialize Database
    await init_db()
    logger.info("Database schema initialized.")

    # 2. Setup Bot & Dispatcher (load API_ID / API_HASH / LOCAL_BOT_API_URL from DB as well as .env)
    session = None
    active_local_api = (settings.LOCAL_BOT_API_URL or "").strip()
    try:
        from bot.database.session import get_db_session
        from bot.database import crud
        async with get_db_session() as db_sess:
            db_api_id = await crud.get_system_setting(db_sess, "telegram_api_id", None)
            db_api_hash = await crud.get_system_setting(db_sess, "telegram_api_hash", None)
            db_local = await crud.get_system_setting(db_sess, "local_bot_api_url", None)
            if db_api_id:
                settings.TELEGRAM_API_ID = str(db_api_id).strip()
            if db_api_hash:
                settings.TELEGRAM_API_HASH = str(db_api_hash).strip()
            if db_local is not None:
                active_local_api = str(db_local).strip()
    except Exception as e:
        logger.debug(f"Could not read API settings from DB: {e}")

    if active_local_api:
        settings.LOCAL_BOT_API_URL = active_local_api
        server = TelegramAPIServer.from_base(active_local_api, is_local=True)
        session = AiohttpSession(api=server)
        logger.info(f"Local Bot API Server enabled: {active_local_api} (2GB upload limit active)")

    bot = Bot(
        token=token,
        session=session,
        default=DefaultBotProperties(parse_mode=None)  # No global default: each send sets its own parse_mode via safe_* helpers
    )
    dp = Dispatcher()

    # 3. Register Middlewares
    dp.message.outer_middleware(AuthAndReferralMiddleware())
    dp.callback_query.outer_middleware(AuthAndReferralMiddleware())

    dp.message.middleware(RateLimitMiddleware())
    # Force-join is checked exclusively when a download link/request is initiated

    # Global error handler: catches ANY unhandled TelegramBadRequest parse error
    # and prevents the bot from crashing or going silent.
    @dp.errors()
    async def global_telegram_error_handler(event: ErrorEvent):
        exc = event.exception
        if isinstance(exc, TelegramBadRequest):
            err = str(exc).lower()
            if "can't parse" in err or "parse" in err:
                logger.warning(f"Unhandled Markdown parse error (suppressed): {exc}")
                return True  # Suppress - don't re-raise
            elif "not modified" in err:
                return True  # Harmless - suppress
        logger.error(f"Unhandled Telegram error: {exc}", exc_info=True)
        return False  # Let other errors propagate

    # 4. Include Routers
    # Admin Routers First
    dp.include_router(admin_panel.router)
    dp.include_router(admin_users.router)
    dp.include_router(admin_groups.router)
    dp.include_router(admin_broadcast.router)
    dp.include_router(admin_settings.router)
    dp.include_router(admin_support.router)
    dp.include_router(admin_exemptions.router)
    dp.include_router(admin_cookies.router)
    dp.include_router(admin_backup.router)
    dp.include_router(admin_downloads.router)
    dp.include_router(admin_archive.router)
    dp.include_router(admin_activity.router)

    # User Routers
    dp.include_router(start.router)
    dp.include_router(user_settings_handler.router)
    dp.include_router(history.router)
    dp.include_router(support.router)
    dp.include_router(inline.router)
    dp.include_router(group.router)
    dp.include_router(story_monitor.router)
    dp.include_router(download.router)  # Download router catches links

    # 5. Start Queue Workers & Background Services
    account_pool.set_bot(bot)
    queue_manager.start(bot)
    story_monitor_service.start(bot)
    backup_service.start(bot)
    daily_report_service.start(bot)
    cleanup_service.start(bot)

    try:
        # Delete any pending updates to start fresh
        await bot.delete_webhook(drop_pending_updates=True)
        bot_info = await bot.get_me()
        if bot_info.username and (not settings.BOT_USERNAME or settings.BOT_USERNAME == "YOUR_BOT_USERNAME"):
            settings.BOT_USERNAME = bot_info.username
        logger.info(f"Bot @{bot_info.username} is running successfully!")

        # Register clean native Telegram slash commands menu for better UX
        try:
            await bot.set_my_commands([
                BotCommand(command="start", description="شروع و منوی اصلی"),
                BotCommand(command="platforms", description="پلتفرم‌های پشتیبانی‌شده و نمونه‌ها"),
                BotCommand(command="account", description="حساب کاربری و سهمیه"),
                BotCommand(command="settings", description="تنظیمات کیفیت و فرمت"),
                BotCommand(command="history", description="تاریخچه دانلودها"),
                BotCommand(command="monitor", description="استوریچک اینستاگرام"),
                BotCommand(command="help", description="راهنما و نمونه لینک‌ها"),
                BotCommand(command="groupsettings", description="تنظیمات ربات در گروه"),
                BotCommand(command="cancel", description="لغو عملیات جاری"),
            ])
        except Exception as e:
            logger.warning(f"Failed to register bot commands menu: {e}")

        await dp.start_polling(bot)
    finally:
        logger.info("Shutting down bot and worker queues...")
        await cleanup_service.stop()
        await daily_report_service.stop()
        await story_monitor_service.stop()
        await queue_manager.stop()
        try:
            from bot.services.mtproto_uploader import mtproto_uploader
            await mtproto_uploader.stop()
        except Exception:
            pass
        await bot.session.close()
        logger.info("Shutdown completed.")

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Bot stopped by user.")
