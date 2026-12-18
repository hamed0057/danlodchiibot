import asyncio
import logging
from typing import Optional
from aiogram import Router, F, Bot
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
)
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter, TelegramBadRequest
from sqlalchemy import select

from bot.config import settings
from bot.database.session import get_db_session
from bot.database.models import User
from bot.database import crud

logger = logging.getLogger(__name__)
router = Router(name="admin_broadcast_router")

def is_admin_filter(event) -> bool:
    user = event.from_user
    return user is not None and settings.is_admin(user.id)

router.message.filter(is_admin_filter)
router.callback_query.filter(is_admin_filter)

class BroadcastState(StatesGroup):
    waiting_for_content = State()
    waiting_for_button = State()
    waiting_for_audience = State()
    confirm_send = State()

@router.callback_query(F.data == "admin_broadcast")
async def cb_admin_broadcast(callback: CallbackQuery, state: FSMContext):
    await state.set_state(BroadcastState.waiting_for_content)
    text = (
        "📢 **ارسال همگانی هدفمند (Smart Broadcast)**\n\n"
        "لطفاً پیامی که می‌خواهید ارسال شود را بفرستید یا فوروارد کنید.\n\n"
        "پشتیبانی از:\n"
        "• پیام متنی معمولی\n"
        "• عکس یا ویدیو با کپشن\n"
        "• فایل، گیف یا استیکر\n"
        "• فوروارد مستقیم از کانال یا چت دیگر\n\n"
        "(برای لغو عملیات /cancel را بفرستید)"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="❌ انصراف", callback_data="admin_menu")
    ]])
    await callback.message.edit_text(text, reply_markup=kb)


@router.message(BroadcastState.waiting_for_content, F.text == "/cancel")
async def cancel_broadcast(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("ارسال همگانی لغو شد.")


@router.message(BroadcastState.waiting_for_content)
async def receive_broadcast_content(message: Message, state: FSMContext):
    await state.update_data(
        content_chat_id=message.chat.id,
        content_message_id=message.message_id
    )
    await state.set_state(BroadcastState.waiting_for_button)

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⏩ بدون دکمه شیشه‌ای (انتخاب مخاطبان)", callback_data="broadcast_no_btn")],
        [InlineKeyboardButton(text="❌ لغو", callback_data="admin_menu")]
    ])
    await message.answer(
        "آیا می‌خواهید به زیر این پیام، یک دکمه شیشه‌ای اضافه کنید؟\n\n"
        "در صورت تمایل، متن و لینک دکمه را با علامت خط عمودی `|` مانند زیر بفرستید:\n"
        "`کانال ما | https://t.me/example`\n\n"
        "در غیر این صورت دکمه «بدون دکمه» را بزنید.",
        reply_markup=kb
    )


@router.callback_query(BroadcastState.waiting_for_button, F.data == "broadcast_no_btn")
async def cb_broadcast_no_btn(callback: CallbackQuery, state: FSMContext):
    await state.update_data(btn_text=None, btn_url=None)
    await show_audience_selection(callback.message, state)


@router.message(BroadcastState.waiting_for_button, F.text)
async def receive_broadcast_btn(message: Message, state: FSMContext):
    parts = message.text.split("|")
    if len(parts) == 2 and parts[1].strip().startswith(("http://", "https://", "tg://")):
        btn_text = parts[0].strip()
        btn_url = parts[1].strip()
        await state.update_data(btn_text=btn_text, btn_url=btn_url)
        await show_audience_selection(message, state)
    else:
        await message.answer(
            "⚠️ فرمت ارسالی اشتباه است. لطفاً به این شکل بفرستید:\n"
            "`عنوان دکمه | https://t.me/...`\n"
            "یا دکمه «بدون دکمه» را انتخاب کنید."
        )


async def show_audience_selection(message: Message, state: FSMContext):
    async with get_db_session() as session:
        counts = await crud.get_broadcast_audiences_count(session)

    text = (
        "🎯 **انتخاب جامعه هدف ارسال همگانی (Smart Broadcast)**\n\n"
        "پیام شما باید برای چه گروهی از مخاطبان ارسال شود؟\n\n"
        "💡 یکی از دسته‌های زیر را انتخاب نمایید:"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text=f"👥 همه کاربران ربات ({counts['all']} نفر)", callback_data="aud_all")
        ],
        [
            InlineKeyboardButton(text=f"⚡ کاربران فعال امروز ({counts['active_today']} نفر)", callback_data="aud_active_today")
        ],
        [
            InlineKeyboardButton(text=f"🪫 کاربران بدون سهمیه ({counts['exhausted_quota']} نفر)", callback_data="aud_exhausted_quota")
        ],
        [
            InlineKeyboardButton(text=f"💤 غایبان بیش از ۳ روز ({counts['inactive_3days']} نفر)", callback_data="aud_inactive_3days")
        ],
        [
            InlineKeyboardButton(text="❌ انصراف", callback_data="admin_menu")
        ]
    ])
    await message.answer(text, reply_markup=kb)
    await state.set_state(BroadcastState.waiting_for_audience)


@router.callback_query(BroadcastState.confirm_send, F.data == "reselect_audience")
async def cb_reselect_audience(callback: CallbackQuery, state: FSMContext):
    await show_audience_selection(callback.message, state)


@router.callback_query(BroadcastState.waiting_for_audience, F.data.startswith("aud_"))
async def cb_select_audience(callback: CallbackQuery, state: FSMContext):
    aud_type = callback.data.replace("aud_", "")
    aud_titles = {
        "all": "👥 همه کاربران ربات",
        "active_today": "⚡ کاربران فعال امروز",
        "exhausted_quota": "🪫 کاربران با سهمیه پایان‌یافته",
        "inactive_3days": "💤 کاربران غایب بیش از ۳ روز (بازگشت به ربات)"
    }
    aud_title = aud_titles.get(aud_type, "همه کاربران")
    await state.update_data(audience_type=aud_type, audience_title=aud_title)

    data = await state.get_data()
    async with get_db_session() as session:
        target_users = await crud.get_targeted_broadcast_users(session, aud_type)
    total = len(target_users)

    text = (
        "📢 **تأییدیه نهایی ارسال همگانی هدفمند**\n\n"
        f"🎯 جامعه هدف انتخابی: **{aud_title}**\n"
        f"👥 تعداد گیرندگان هدف: **{total} نفر**\n"
        f"🔗 دکمه شیشه‌ای: {data.get('btn_text') or 'ندارد'}\n\n"
        "آیا برای شروع ارسال مطمئن هستید؟"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✅ بله، ارسال آغاز شود", callback_data="start_broadcast_now"),
            InlineKeyboardButton(text="❌ انصراف", callback_data="admin_menu")
        ],
        [
            InlineKeyboardButton(text="🔙 تغییر جامعه هدف", callback_data="reselect_audience")
        ]
    ])
    await callback.message.edit_text(text, reply_markup=kb)
    await state.set_state(BroadcastState.confirm_send)


@router.callback_query(BroadcastState.confirm_send, F.data == "start_broadcast_now")
async def cb_start_broadcast(callback: CallbackQuery, state: FSMContext, bot: Bot):
    data = await state.get_data()
    await state.clear()
    
    source_chat_id = data["content_chat_id"]
    source_msg_id = data["content_message_id"]
    btn_text = data.get("btn_text")
    btn_url = data.get("btn_url")
    aud_type = data.get("audience_type", "all")
    aud_title = data.get("audience_title", "همه کاربران")

    reply_markup = None
    if btn_text and btn_url:
        reply_markup = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=btn_text, url=btn_url)
        ]])

    progress_msg = await callback.message.edit_text(
        f"⏳ در حال آماده‌سازی و استخراج لیست مخاطبان «{aud_title}»..."
    )

    # Spawn background task
    asyncio.create_task(
        run_broadcast_worker(
            bot=bot,
            source_chat_id=source_chat_id,
            source_msg_id=source_msg_id,
            reply_markup=reply_markup,
            progress_chat_id=callback.message.chat.id,
            progress_msg_id=progress_msg.message_id,
            audience_type=aud_type,
            audience_title=aud_title
        )
    )


async def run_broadcast_worker(
    bot: Bot,
    source_chat_id: int,
    source_msg_id: int,
    reply_markup: Optional[InlineKeyboardMarkup],
    progress_chat_id: int,
    progress_msg_id: int,
    audience_type: str = "all",
    audience_title: str = "همه کاربران"
):
    async with get_db_session() as session:
        users = await crud.get_targeted_broadcast_users(session, audience_type)

    total = len(users)
    sent = 0
    failed = 0

    if total == 0:
        try:
            await bot.edit_message_text(
                chat_id=progress_chat_id,
                message_id=progress_msg_id,
                text=f"⚠️ هیچ کاربری در گروه هدف «{audience_title}» یافت نشد."
            )
        except Exception:
            pass
        return

    for idx, uid in enumerate(users, 1):
        try:
            await bot.copy_message(
                chat_id=uid,
                from_chat_id=source_chat_id,
                message_id=source_msg_id,
                reply_markup=reply_markup
            )
            sent += 1
        except TelegramForbiddenError:
            failed += 1
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after)
            try:
                await bot.copy_message(
                    chat_id=uid,
                    from_chat_id=source_chat_id,
                    message_id=source_msg_id,
                    reply_markup=reply_markup
                )
                sent += 1
            except Exception:
                failed += 1
        except Exception:
            failed += 1

        # Safe rate limiting: 25-30 msg/sec
        await asyncio.sleep(0.04)

        # Update progress every 50 users or at finish
        if idx % 50 == 0 or idx == total:
            pct = int((idx / total) * 100) if total else 100
            try:
                await bot.edit_message_text(
                    chat_id=progress_chat_id,
                    message_id=progress_msg_id,
                    text=(
                        f"📢 **پیشرفت ارسال همگانی: {pct}%**\n"
                        f"🎯 جامعه هدف: **{audience_title}**\n\n"
                        f"👥 پردازش شده: {idx} از {total}\n"
                        f"✅ ارسال موفق: {sent}\n"
                        f"❌ ناموفق (بلاک): {failed}"
                    )
                )
            except Exception:
                pass

    # Final completion message
    try:
        await bot.send_message(
            chat_id=progress_chat_id,
            text=(
                "✅ **ارسال همگانی با موفقیت به پایان رسید!**\n\n"
                f"🎯 جامعه هدف: **{audience_title}**\n"
                f"• کل مخاطبان هدف: {total}\n"
                f"• ارسال موفق: {sent}\n"
                f"• ناموفق: {failed}"
            )
        )
    except Exception:
        pass
