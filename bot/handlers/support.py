import logging
from aiogram import Router, F, Bot
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup

from bot.config import settings
from bot.database.session import get_db_session
from bot.database import crud
from bot.utils.keyboards import get_main_keyboard, get_admin_reply_keyboard, ikb_btn
from bot.utils.telegram_helpers import safe_answer

logger = logging.getLogger(__name__)
router = Router(name="support_router")

class SupportState(StatesGroup):
    waiting_for_message = State()

@router.message(F.text == "💬 پشتیبانی")
async def btn_support(message: Message, state: FSMContext):
    await state.set_state(SupportState.waiting_for_message)
    cancel_kb = InlineKeyboardMarkup(inline_keyboard=[[
        ikb_btn(text="❌ انصراف", callback_data="cancel_flow", style="danger")
    ]])
    await safe_answer(
        message,
        "💬 **بخش پشتیبانی ربات دانلودچی**\n\n"
        "لطفاً سؤال، نظر یا مشکل خود را در قالب یک پیام متنی بنویسید و ارسال کنید:",
        reply_markup=cancel_kb
    )


@router.callback_query(F.data == "open_support")
async def cb_open_support(callback: CallbackQuery, state: FSMContext):
    await state.set_state(SupportState.waiting_for_message)
    cancel_kb = InlineKeyboardMarkup(inline_keyboard=[[
        ikb_btn(text="❌ انصراف", callback_data="cancel_flow", style="danger")
    ]])
    await safe_answer(
        callback.message,
        "💬 **بخش پشتیبانی ربات دانلودچی**\n\n"
        "لطفاً سؤال، نظر یا مشکل خود را در قالب یک پیام متنی بنویسید و ارسال کنید:",
        reply_markup=cancel_kb
    )
    await callback.answer()



@router.message(SupportState.waiting_for_message, F.text == "/cancel")
async def cancel_support(message: Message, state: FSMContext):
    await state.clear()
    is_adm = settings.is_admin(message.from_user.id)
    reply_kb = get_admin_reply_keyboard() if is_adm else get_main_keyboard()
    await message.answer("عملیات ارسال تیکت لغو شد.", reply_markup=reply_kb)

@router.message(SupportState.waiting_for_message, F.text)
async def submit_support_message(message: Message, state: FSMContext, bot: Bot):
    text = message.text.strip()
    user = message.from_user
    async with get_db_session() as session:
        ticket = await crud.create_support_ticket(
            session=session,
            user_id=user.id,
            text=text,
            message_id=message.message_id
        )
        db_user = await crud.get_user_by_id(session, user.id)
        ref_count, _ = await crud.get_referral_stats(session, user.id)

    await state.clear()
    is_adm = settings.is_admin(user.id)
    reply_kb = get_admin_reply_keyboard() if is_adm else get_main_keyboard()
    await message.answer(
        f"✅ پیام شما با موفقیت ثبت شد (شماره پیگیری: #{ticket.id}).\n"
        "پاسخ کارشناسان پشتیبانی به زودی از طریق همین ربات برای شما ارسال خواهد شد.",
        reply_markup=reply_kb
    )

    # Notify Admins with full user profile info and quick actions
    join_str = db_user.join_date.strftime("%Y/%m/%d %H:%M") if (db_user and db_user.join_date) else "-"
    quota_daily = db_user.daily_quota if db_user else 0
    quota_bonus = (db_user.referral_quota or 0) + (db_user.bonus_quota or 0) if db_user else 0
    total_dl = db_user.total_downloads if db_user else 0
    failed_dl = db_user.failed_downloads if db_user else 0
    is_exempt = db_user.is_exempt_from_force_join if db_user else False
    is_blocked = db_user.is_blocked if db_user else False

    status_str = "⛔ مسدود" if is_blocked else "🟢 فعال"
    exempt_str = "🟢 دارد (معاف ۵۰۰)" if is_exempt else "⚪ ندارد (عادی)"

    admin_notify_text = (
        f"📩 **تیکت پشتیبانی جدید (#{ticket.id})**\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"👤 **فرستنده:** `{user.full_name}`\n"
        f"🏷 **یوزرنیم:** @{user.username if user.username else 'ندارد'}\n"
        f"🆔 **شناسه عددی:** `{user.id}`\n"
        f"📊 **وضعیت:** {status_str} | {exempt_str}\n"
        f"📅 **تاریخ عضویت:** {join_str}\n\n"
        f"👥 **تعداد زیرمجموعه‌ها:** **{ref_count}** نفر\n"
        f"📥 **سهمیه روزانه:** **{quota_daily}**\n"
        f"🎁 **سهمیه هدیه/دعوت:** **{quota_bonus}**\n"
        f"⚡ **دانلودهای موفق:** **{total_dl}** | **ناموفق:** **{failed_dl}**\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"📝 **متن پیام کاربر:**\n"
        f"{text}"
    )

    toggle_exempt_text = "🛡 لغو معافیت ۵۰۰" if is_exempt else "🛡 اعطای معافیت ۵۰۰"
    toggle_block_text = "🟢 رفع انسداد" if is_blocked else "⛔ مسدود کردن"

    admin_kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text=f"✍️ پاسخ به تیکت #{ticket.id}",
                callback_data=f"reply_ticket:{ticket.id}"
            )
        ],
        [
            InlineKeyboardButton(text="➕ ۵ سهمیه روزانه", callback_data=f"user_quota:{user.id}:+5"),
            InlineKeyboardButton(text="🎁 +۱۰ سهمیه هدیه", callback_data=f"user_bonus:{user.id}:+10")
        ],
        [
            InlineKeyboardButton(text=toggle_exempt_text, callback_data=f"user_exempt:{user.id}"),
            InlineKeyboardButton(text=toggle_block_text, callback_data=f"user_block:{user.id}")
        ]
    ])

    from bot.utils.telegram_helpers import safe_send
    for admin_id in settings.admin_id_list:
        try:
            await safe_send(
                bot,
                chat_id=admin_id,
                text=admin_notify_text,
                reply_markup=admin_kb
            )
        except Exception as e:
            logger.warning(f"Could not notify admin {admin_id} about ticket {ticket.id}: {e}")
