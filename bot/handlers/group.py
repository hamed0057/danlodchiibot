import logging
from aiogram import Router, F
from aiogram.types import Message, ChatMemberUpdated
from aiogram.filters import ChatMemberUpdatedFilter, JOIN_TRANSITION, LEAVE_TRANSITION

from bot.config import settings
from bot.database.session import get_db_session
from bot.database import crud

logger = logging.getLogger(__name__)
router = Router(name="group_router")

@router.my_chat_member(ChatMemberUpdatedFilter(member_status_changed=JOIN_TRANSITION))
async def bot_added_to_group(event: ChatMemberUpdated):
    """Fires when bot is added to a group or supergroup."""
    chat = event.chat
    if chat.type in ["group", "supergroup"]:
        async with get_db_session() as session:
            await crud.get_or_create_group(session, chat.id, chat.title)
        logger.info(f"Bot added to group {chat.title} ({chat.id})")


@router.my_chat_member(ChatMemberUpdatedFilter(member_status_changed=LEAVE_TRANSITION))
async def bot_removed_from_group(event: ChatMemberUpdated):
    """Fires when bot is removed from a group."""
    chat = event.chat
    if chat.type in ["group", "supergroup"]:
        async with get_db_session() as session:
            await crud.set_group_active(session, chat.id, False)
        logger.info(f"Bot removed from group {chat.title} ({chat.id})")
