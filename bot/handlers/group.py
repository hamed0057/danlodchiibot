import logging
from aiogram import Router, F, Bot
from aiogram.filters import Command, ChatMemberUpdatedFilter, JOIN_TRANSITION, LEAVE_TRANSITION
from aiogram.types import Message, CallbackQuery, ChatMemberUpdated, InlineKeyboardMarkup

from bot.config import settings
from bot.database.session import get_db_session
from bot.database import crud
from bot.utils.keyboards import ikb_btn
from bot.utils.telegram_helpers import safe_answer, safe_edit

logger = logging.getLogger(__name__)
router = Router(name="group_router")


async def _is_group_admin(bot: Bot, chat_id: int, user_id: int) -> bool:
    if settings.is_admin(user_id):
        return True
    try:
        member = await bot.get_chat_member(chat_id, user_id)
        return member.status in ("administrator", "creator")
    except Exception:
        return False


def _render_group_settings_view(gs: dict) -> tuple[str, InlineKeyboardMarkup]:
    auto_txt = "🟢 فعال" if gs["is_active"] else "🔴 غیرفعال"
    clean_txt = "🟢 فعال (ارسال فقط فایل، بدون پیام اضافه)" if gs["clean_mode"] else "🔴 غیرفعال (همراه پیام وضعیت)"
    btns_txt = "🟢 نمایش" if gs["show_buttons"] else "🔴 مخفی"

    text = (
        "⚙️ **تنظیمات ربات در این گروه**\n\n"
        f"• **دانلود خودکار لینک‌ها:** {auto_txt}\n"
        f"• **حالت تمیز:** {clean_txt}\n"
        f"• **دکمه‌های زیر فایل:** {btns_txt}\n"
        f"• **کل دانلودهای گروه:** **{gs['download_count']}**\n\n"
        "💡 *فقط ادمین‌های گروه می‌توانند این تنظیمات را تغییر دهند.*"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            ikb_btn(
                text=f"دانلود خودکار: {'🟢 فعال' if gs['is_active'] else '🔴 غیرفعال'}",
                callback_data="gset:is_active",
                style="success" if gs["is_active"] else "danger",
            )
        ],
        [
            ikb_btn(
                text=f"حالت تمیز (فقط فایل): {'🟢 فعال' if gs['clean_mode'] else '🔴 غیرفعال'}",
                callback_data="gset:clean_mode",
                style="primary" if gs["clean_mode"] else None,
            )
        ],
        [
            ikb_btn(
                text=f"دکمه‌های زیر فایل: {'🟢 نمایش' if gs['show_buttons'] else '🔴 مخفی'}",
                callback_data="gset:show_buttons",
            )
        ],
    ])
    return text, kb


@router.my_chat_member(ChatMemberUpdatedFilter(member_status_changed=JOIN_TRANSITION))
async def bot_added_to_group(event: ChatMemberUpdated):
    """Fires when bot is added to a group or supergroup."""
    chat = event.chat
    if chat.type in ["group", "supergroup"]:
        async with get_db_session() as session:
            await crud.get_or_create_group(session, chat.id, chat.title)
        logger.info(f"Bot added to group {chat.title} ({chat.id})")
        try:
            await event.bot.send_message(
                chat_id=chat.id,
                text=(
                    "👋 سلام! ربات **دانلودچی** به این گروه اضافه شد.\n\n"
                    "• لینک اینستاگرام، تیک‌تاک، اسپاتیفای، پینترست، ساندکلود یا ردیت را بفرستید تا خودکار دانلود شود.\n"
                    "• حالت پیش‌فرض **تمیز** فعال است (فقط فایل ارسال می‌شود تا چت شلوغ نشود).\n"
                    "• ادمین‌های گروه می‌توانند با دستور `/groupsettings` تنظیمات گروه را تغییر دهند."
                ),
                parse_mode="Markdown",
            )
        except Exception:
            pass


@router.my_chat_member(ChatMemberUpdatedFilter(member_status_changed=LEAVE_TRANSITION))
async def bot_removed_from_group(event: ChatMemberUpdated):
    """Fires when bot is removed from a group."""
    chat = event.chat
    if chat.type in ["group", "supergroup"]:
        async with get_db_session() as session:
            await crud.set_group_active(session, chat.id, False)
        logger.info(f"Bot removed from group {chat.title} ({chat.id})")


@router.message(Command("groupsettings"))
async def cmd_group_settings(message: Message, bot: Bot):
    if message.chat.type not in ("group", "supergroup"):
        await safe_answer(message, "ℹ️ این دستور فقط مخصوص گروه‌ها است. برای تنظیمات شخصی از `/settings` استفاده کنید.")
        return

    if not await _is_group_admin(bot, message.chat.id, message.from_user.id):
        await safe_answer(message, "⛔️ فقط ادمین‌های گروه می‌توانند تنظیمات ربات را تغییر دهند.")
        return

    async with get_db_session() as session:
        await crud.get_or_create_group(session, message.chat.id, message.chat.title)
        gs = await crud.get_group_settings(session, message.chat.id)

    text, kb = _render_group_settings_view(gs)
    await safe_answer(message, text, reply_markup=kb)


@router.callback_query(F.data.startswith("gset:"))
async def cb_group_setting_toggle(callback: CallbackQuery, bot: Bot):
    if not callback.message or callback.message.chat.type not in ("group", "supergroup"):
        await callback.answer()
        return

    if not await _is_group_admin(bot, callback.message.chat.id, callback.from_user.id):
        await callback.answer("⛔️ فقط ادمین‌های گروه اجازه تغییر دارند.", show_alert=True)
        return

    field = callback.data.split(":", 1)[1]
    if field not in ("is_active", "clean_mode", "show_buttons"):
        await callback.answer()
        return

    async with get_db_session() as session:
        gs = await crud.get_group_settings(session, callback.message.chat.id)
        new_val = not bool(gs[field])
        await crud.update_group_settings(
            session,
            callback.message.chat.id,
            title=callback.message.chat.title,
            **{field: new_val}
        )
        updated = await crud.get_group_settings(session, callback.message.chat.id)

    text, kb = _render_group_settings_view(updated)
    await safe_edit(callback.message, text, reply_markup=kb)
    await callback.answer("✅ تنظیمات گروه ذخیره شد.")
