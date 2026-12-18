from aiogram import Router, F, Bot
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup

from bot.config import settings
from bot.database.session import get_db_session
from bot.database import crud

router = Router(name="admin_support_router")

def is_admin_filter(event) -> bool:
    user = event.from_user
    return user is not None and settings.is_admin(user.id)

router.message.filter(is_admin_filter)
router.callback_query.filter(is_admin_filter)

class AdminReplyState(StatesGroup):
    waiting_for_reply_text = State()

@router.callback_query(F.data == "admin_tickets")
async def cb_admin_tickets(callback: CallbackQuery):
    async with get_db_session() as session:
        tickets = await crud.get_open_support_tickets(session, limit=10)

    if not tickets:
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🔙 بازگشت به منو", callback_data="admin_menu")
        ]])
        await callback.message.edit_text("💬 هیچ تیکت پشتیبانی باز و در انتظاری وجود ندارد.", reply_markup=kb)
        return

    lines = ["📩 **فهرست تیکت‌های پشتیبانی باز:**\n"]
    buttons = []

    for t in tickets:
        created_str = t.created_at.strftime("%Y/%m/%d %H:%M") if t.created_at else "-"
        preview = t.text[:50] + ("..." if len(t.text) > 50 else "")
        lines.append(
            f"🎫 **تیکت #{t.id}** (کاربر `{t.user_id}`)\n"
            f"   📅 {created_str}\n"
            f"   📝 {preview}\n"
        )
        buttons.append([
            InlineKeyboardButton(text=f"✍️ پاسخ به تیکت #{t.id}", callback_data=f"reply_ticket:{t.id}")
        ])

    buttons.append([InlineKeyboardButton(text="🔙 بازگشت به منوی اصلی", callback_data="admin_menu")])
    await callback.message.edit_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


@router.callback_query(F.data.startswith("reply_ticket:"))
async def cb_reply_ticket(callback: CallbackQuery, state: FSMContext):
    ticket_id = int(callback.data.split(":")[1])
    await state.set_state(AdminReplyState.waiting_for_reply_text)
    await state.update_data(reply_ticket_id=ticket_id)

    u_info_str = ""
    async with get_db_session() as session:
        ticket = await crud.get_support_ticket_by_id(session, ticket_id)
        if ticket:
            user = await crud.get_user_by_id(session, ticket.user_id)
            ref_count, _ = await crud.get_referral_stats(session, ticket.user_id) if user else (0, 0)
            if user:
                exempt_str = "🟢 معاف" if user.is_exempt_from_force_join else "⚪ عادی"
                u_info_str = (
                    f"👤 کاربر: `{user.first_name or ''} {user.last_name or ''}` (@{user.username or 'ندارد'})\n"
                    f"🆔 شناسه عددی: `{user.telegram_id}`\n"
                    f"👥 زیرمجموعه‌ها: **{ref_count}** نفر | 🛡 ۵۰۰ کانال: {exempt_str}\n"
                    f"📥 سهمیه روزانه: **{user.daily_quota}** | 🎁 سهمیه دعوت/هدیه: **{(user.referral_quota or 0) + (user.bonus_quota or 0)}**\n"
                    f"⚡ کل دانلودها: **{user.total_downloads}**\n\n"
                    f"📝 **متن تیکت:**\n{ticket.text}\n\n"
                )

    text = (
        f"✍️ **پاسخ به تیکت پشتیبانی #{ticket_id}**\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"{u_info_str}"
        "لطفاً متن پاسخ خود را ارسال کنید تا مستقیماً برای این کاربر فرستاده شود:\n"
        "(جهت انصراف /cancel را ارسال کنید)"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="❌ انصراف", callback_data="admin_tickets")
    ]])
    try:
        await callback.message.edit_text(text, reply_markup=kb)
    except Exception:
        await callback.message.answer(text, reply_markup=kb)


@router.message(AdminReplyState.waiting_for_reply_text, F.text == "/cancel")
async def cancel_admin_reply(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("پاسخ به تیکت لغو شد.")


@router.message(AdminReplyState.waiting_for_reply_text, F.text)
async def process_admin_reply_text(message: Message, state: FSMContext, bot: Bot):
    data = await state.get_data()
    ticket_id = data.get("reply_ticket_id")
    reply_text = message.text.strip()
    admin_id = message.from_user.id

    async with get_db_session() as session:
        ticket = await crud.reply_support_ticket(session, ticket_id, admin_id, reply_text)
        if not ticket:
            await state.clear()
            await message.answer("❌ تیکت مورد نظر یافت نشد.")
            return

        target_user_id = ticket.user_id

    # Deliver reply to the user in Telegram
    try:
        user_msg = (
            f"💬 **پاسخ تیم پشتیبانی به تیکت #{ticket_id}:**\n\n"
            f"{reply_text}\n\n"
            "🌹 در صورت نیاز به راهنمایی بیشتر می‌توانید مجدداً پیام ارسال کنید."
        )
        from bot.utils.telegram_helpers import safe_send
        await safe_send(bot, chat_id=target_user_id, text=user_msg)
        await message.answer(f"✅ پاسخ با موفقیت برای کاربر ({target_user_id}) ارسال شد.")
    except Exception as e:
        await message.answer(f"⚠️ پاسخ در دیتابیس ثبت شد اما ارسال به کاربر با خطا مواجه گردید: {e}")

    await state.clear()
