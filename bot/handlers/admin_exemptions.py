import logging
from aiogram import Router, F, Bot
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup

from bot.config import settings
from bot.database.session import get_db_session
from bot.database import crud
from bot.downloader.account_pool import account_pool

logger = logging.getLogger(__name__)
router = Router(name="admin_exemptions_router")

def is_admin_filter(event) -> bool:
    user = event.from_user
    return user is not None and settings.is_admin(user.id)

router.message.filter(is_admin_filter)
router.callback_query.filter(is_admin_filter)

class ExemptUserState(StatesGroup):
    waiting_for_user_id = State()

# -------------------------------------------------------------
# 500-Channel Exemption Management
# -------------------------------------------------------------
@router.callback_query(F.data == "admin_exemptions")
async def cb_admin_exemptions(callback: CallbackQuery):
    async with get_db_session() as session:
        pending = await crud.get_pending_exemption_requests(session, limit=50)
        exempt_users = await crud.get_exempt_users(session, limit=50)

    text = (
        "🛡 **مدیریت معافیت‌های سقف ۵۰۰ کانال**\n\n"
        "کاربرانی که سقف عضویت ۵۰۰ کانال تلگرامشان پر است، نمی‌توانند در کانال‌های حامی عضو شوند.\n"
        "در این بخش می‌توانید این افراد را از قفل عضویت اجباری معاف کنید.\n\n"
        f"⏳ درخواست‌های در انتظار بررسی: **{len(pending)} عدد**\n"
        f"👥 کل کاربران معاف‌شده: **{len(exempt_users)} نفر**"
    )

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text=f"📋 درخواست‌های در انتظار ({len(pending)})", callback_data="admin_exempt_pending")
        ],
        [
            InlineKeyboardButton(text="👥 مشاهده کاربران معاف", callback_data="admin_exempt_list"),
            InlineKeyboardButton(text="➕ معاف‌سازی دستی", callback_data="admin_exempt_add")
        ],
        [
            InlineKeyboardButton(text="🔙 بازگشت به منوی اصلی", callback_data="admin_menu")
        ]
    ])
    await callback.message.edit_text(text, reply_markup=kb)


@router.callback_query(F.data == "admin_exempt_pending")
async def cb_admin_exempt_pending(callback: CallbackQuery):
    async with get_db_session() as session:
        pending = await crud.get_pending_exemption_requests(session, limit=10)

    if not pending:
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🔙 بازگشت", callback_data="admin_exemptions")
        ]])
        await callback.message.edit_text("✅ در حال حاضر هیچ درخواستی در انتظار بررسی نیست.", reply_markup=kb)
        return

    await callback.message.delete()

    for req in pending:
        async with get_db_session() as session:
            user = await crud.get_user_by_id(session, req.user_id)

        name_str = f"{user.first_name or ''} {user.last_name or ''}".strip() if user else "کاربر"
        user_mention = f"@{user.username}" if user and user.username else "ندارد"
        date_str = req.created_at.strftime("%Y/%m/%d %H:%M") if req.created_at else "-"

        text = (
            f"🆘 **درخواست معافیت #{req.id}**\n\n"
            f"👤 نام: `{name_str}`\n"
            f"🆔 شناسه: `{req.user_id}`\n"
            f"🏷 یوزرنیم: `{user_mention}`\n"
            f"📅 تاریخ درخواست: {date_str}\n"
            f"📝 دلیل: سقف عضویت ۵۰۰ کانال پر شده است."
        )

        kb = InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ تایید و معاف کردن", callback_data=f"exempt_app:{req.id}"),
                InlineKeyboardButton(text="❌ رد درخواست", callback_data=f"exempt_rej:{req.id}")
            ]
        ])
        await callback.message.answer(text, reply_markup=kb)

    # Final navigation button
    await callback.message.answer(
        "👆 لیست درخواست‌های در انتظار بالا آورده شد.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🔙 بازگشت به منوی معافیت‌ها", callback_data="admin_exemptions")
        ]])
    )


@router.callback_query(F.data.startswith("exempt_app:") | F.data.startswith("exempt_rej:"))
async def cb_resolve_exemption(callback: CallbackQuery, bot: Bot):
    action, req_id_str = callback.data.split(":")
    req_id = int(req_id_str)
    approve = (action == "exempt_app")

    async with get_db_session() as session:
        resolved = await crud.resolve_exemption_request(
            session=session,
            request_id=req_id,
            admin_id=callback.from_user.id,
            approve=approve
        )

    if not resolved:
        await callback.answer("درخواست یافت نشد یا قبلاً بررسی شده است.", show_alert=True)
        return

    status_str = "✅ تایید شد و کاربر از عضویت اجباری معاف گردید." if approve else "❌ رد شد."
    await callback.answer(status_str)
    try:
        await callback.message.edit_text(f"{callback.message.text}\n\n**وضعیت:** {status_str}")
    except Exception:
        pass

    # Notify user
    try:
        if approve:
            notify_text = (
                "🎉 **درخواست معافیت شما تایید شد!**\n\n"
                "با توجه به پر بودن سقف ۵۰۰ کانال تلگرام شما، دسترسی شما به ربات بدون نیاز به عضویت در کانال‌های حامی فعال گردید.\n"
                "اکنون می‌توانید به راحتی هر لینکی را برای دانلود ارسال کنید."
            )
        else:
            notify_text = (
                "⚠️ **درخواست معافیت شما از سوی مدیریت رد شد.**\n\n"
                "لطفاً جهت استفاده از ربات در کانال‌های حامی عضو شوید یا با پشتیبانی ارتباط برقرار نمایید."
            )
        await bot.send_message(chat_id=resolved.user_id, text=notify_text)
    except Exception as e:
        logger.warning(f"Could not notify user {resolved.user_id} of exemption status: {e}")


@router.callback_query(F.data == "admin_exempt_list")
async def cb_admin_exempt_list(callback: CallbackQuery):
    async with get_db_session() as session:
        exempt_users = await crud.get_exempt_users(session, limit=30)

    if not exempt_users:
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🔙 بازگشت", callback_data="admin_exemptions")
        ]])
        await callback.message.edit_text("در حال حاضر هیچ کاربری در لیست معافیت قرار ندارد.", reply_markup=kb)
        return

    lines = ["👥 **لیست کاربران معاف از قفل عضویت اجباری (سقف ۵۰۰ کانال):**\n"]
    for idx, u in enumerate(exempt_users, 1):
        u_name = f"@{u.username}" if u.username else (u.first_name or "کاربر")
        lines.append(f"{idx}. {u_name} (`{u.telegram_id}`) — دانلودها: {u.total_downloads}")

    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🔙 بازگشت", callback_data="admin_exemptions")
    ]])
    await callback.message.edit_text("\n".join(lines), reply_markup=kb)


@router.callback_query(F.data == "admin_exempt_add")
async def cb_admin_exempt_add(callback: CallbackQuery, state: FSMContext):
    await state.set_state(ExemptUserState.waiting_for_user_id)
    text = (
        "➕ **معاف‌سازی دستی کاربر**\n\n"
        "لطفاً شناسه عددی (Telegram ID) کاربر را ارسال کنید:"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="❌ انصراف", callback_data="admin_exemptions")
    ]])
    await callback.message.edit_text(text, reply_markup=kb)


@router.message(ExemptUserState.waiting_for_user_id, F.text)
async def process_manual_exemption(message: Message, state: FSMContext, bot: Bot):
    text = message.text.strip()
    if not text.isdigit():
        await message.answer("⚠️ لطفاً یک شناسه عددی معتبر ارسال کنید.")
        return

    target_uid = int(text)
    await state.clear()

    async with get_db_session() as session:
        user = await crud.get_user_by_id(session, target_uid)
        if not user:
            await message.answer(f"❌ کاربری با شناسه `{target_uid}` در دیتابیس یافت نشد.")
            return

        await crud.set_user_force_join_exemption(session, target_uid, True)

    await message.answer(
        f"✅ کاربر `{target_uid}` با موفقیت از قفل عضویت اجباری کانال‌ها معاف شد.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🔙 منوی معافیت‌ها", callback_data="admin_exemptions")
        ]])
    )

    try:
        await bot.send_message(
            chat_id=target_uid,
            text="🎉 حساب شما توسط مدیریت از عضویت اجباری در کانال‌ها معاف شد. اکنون می‌توانید بدون محدودیت دانلود کنید."
        )
    except Exception:
        pass
