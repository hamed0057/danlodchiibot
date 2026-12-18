import logging
from typing import Callable, Dict, Any, Awaitable, List
from aiogram import BaseMiddleware, Bot
from aiogram.types import Message, CallbackQuery, TelegramObject
from aiogram.enums import ChatMemberStatus

from bot.config import settings
from bot.database.session import get_db_session
from bot.database import crud
from bot.database.models import MandatoryChannel

logger = logging.getLogger(__name__)


async def get_unjoined_channels(bot: Bot, user_id: int) -> List[MandatoryChannel]:
    """
    Checks if a user is a member of all active mandatory sponsor channels.
    Returns the list of unjoined channels. If admin or exempt or all joined, returns [].
    """
    if settings.is_admin(user_id):
        return []

    async with get_db_session() as session:
        user = await crud.get_user_by_id(session, user_id)
        if user and user.is_exempt_from_force_join:
            return []

        channels = await crud.get_active_channels(session)
        if not channels:
            return []

        unjoined = []
        for ch in channels:
            try:
                member = await bot.get_chat_member(chat_id=ch.channel_id, user_id=user_id)
                if member.status in [ChatMemberStatus.LEFT, ChatMemberStatus.KICKED]:
                    unjoined.append(ch)
            except Exception as e:
                logger.warning(f"Could not check membership for channel {ch.channel_id}: {e}")
                # If bot cannot check (e.g. not admin in channel), do not block user
                continue
        return unjoined


def get_clean_join_message() -> str:
    """Returns a gentle, minimal, and polite Persian message asking the user to join the sponsor channel."""
    return (
        "📥 **برای شروع دانلود، لطفاً در کانال زیر عضو شوید:**\n\n"
        "برای استفاده از خدمات ربات و دریافت فایل‌ها، کافیست در کانال ما عضو شوید ❤️\n\n"
        "👇 پس از عضویت، دکمه **«✅ عضو شدم (ادامه دانلود)»** را لمس کنید تا دانلود شما فوراً انجام شود:"
    )




class ForceJoinMiddleware(BaseMiddleware):
    """
    Legacy/pass-through middleware kept for compatibility.
    Force join checks are now invoked specifically when a user submits a download link,
    ensuring /start, settings, help, and menus remain completely unobstructed.
    """
    async def __call__(
        self,
        handler: Callable[[TelegramObject, Dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: Dict[str, Any]
    ) -> Any:
        return await handler(event, data)

