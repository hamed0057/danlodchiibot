import logging
from typing import Callable, Dict, Any, Awaitable
from aiogram import BaseMiddleware, Bot
from aiogram.types import Message, CallbackQuery, TelegramObject

from bot.config import settings
from bot.database.session import get_db_session
from bot.database import crud
from bot.utils.telegram_helpers import safe_send

logger = logging.getLogger(__name__)

class AuthAndReferralMiddleware(BaseMiddleware):
    async def __call__(
        self,
        handler: Callable[[TelegramObject, Dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: Dict[str, Any]
    ) -> Any:
        user = None
        if isinstance(event, Message):
            user = event.from_user
        elif isinstance(event, CallbackQuery):
            user = event.from_user

        if not user or user.is_bot:
            return await handler(event, data)

        # Parse referrer_id if message is /start <ref_id> (supports both raw ID and ref_ID)
        referrer_id = None
        if isinstance(event, Message) and event.text and event.text.startswith("/start "):
            parts = event.text.split()
            if len(parts) > 1:
                arg = parts[1]
                if arg.startswith("ref_"):
                    arg = arg[4:]
                if arg.isdigit():
                    ref_candidate = int(arg)
                    if ref_candidate != user.id:
                        referrer_id = ref_candidate

        async with get_db_session() as session:
            db_user, is_new = await crud.get_or_create_user(
                session=session,
                telegram_id=user.id,
                username=user.username,
                first_name=user.first_name,
                last_name=user.last_name,
                referrer_id=referrer_id,
                default_daily_quota=settings.DEFAULT_DAILY_QUOTA
            )

            # Check if user is blocked
            if db_user.is_blocked and not settings.is_admin(user.id):
                if isinstance(event, Message):
                    await event.answer("⛔ دسترسی حساب کاربری شما به ربات مسدود شده است.")
                elif isinstance(event, CallbackQuery):
                    await event.answer("⛔ حساب شما مسدود است.", show_alert=True)
                return

            # If user is new and was referred, credit referrer
            if is_new and referrer_id:
                reward_awarded = await crud.process_referral_award(
                    session=session,
                    invited_id=user.id,
                    referrer_id=referrer_id,
                    reward_amount=settings.DEFAULT_REFERRAL_REWARD
                )
                if reward_awarded:
                    bot: Bot = data.get("bot")
                    if bot:
                        try:
                            ref_count, _ = await crud.get_referral_stats(session, referrer_id)
                            await safe_send(
                                bot,
                                chat_id=referrer_id,
                                text=(
                                    f"🎉 **یک کاربر جدید با لینک دعوت شما عضو ربات شد!**\n\n"
                                    f"🎁 سقف دانلود روزانه شما برای همیشه **+{settings.DEFAULT_REFERRAL_REWARD} دانلود در روز** افزایش یافت!\n"
                                    f"👥 مجموع دعوت‌های شما: **{ref_count} نفر**\n"
                                    f"⚡ این سهمیه یکبار مصرف نیست و هر روز به صورت خودکار برای شما شارژ می‌شود."
                                )
                            )
                        except Exception as e:
                            logger.warning(f"Could not notify referrer {referrer_id}: {e}")

            data["db_user"] = db_user

        return await handler(event, data)
