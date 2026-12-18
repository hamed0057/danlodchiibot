import html
from aiogram import Router, F
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup

from bot.config import settings
from bot.database.session import get_db_session
from bot.database import crud
from bot.database.models import User

router = Router(name="admin_users_router")

def is_admin_filter(event) -> bool:
    user = event.from_user
    return user is not None and settings.is_admin(user.id)

router.message.filter(is_admin_filter)
router.callback_query.filter(is_admin_filter)


class UserSearchState(StatesGroup):
    waiting_for_query = State()


def _format_user_card(user: User, ref_count: int, page: int = 1, order: str = "join_date") -> tuple[str, InlineKeyboardMarkup]:
    """Generates the full profile card text and management inline buttons for a specific user."""
    status_str = "⛔ مسدود (بلاک)" if user.is_blocked else "🟢 فعال"
    join_str = user.join_date.strftime("%Y/%m/%d %H:%M") if user.join_date else "-"
    last_act_str = user.last_active.strftime("%Y/%m/%d %H:%M") if user.last_active else "-"
    exempt_str = "🟢 معاف از ۵۰۰ کانال" if user.is_exempt_from_force_join else "⚪ عادی (الزام جوین)"
    
    full_name = html.escape(f"{user.first_name or ''} {user.last_name or ''}".strip() or "کاربر تلگرام")
    username_str = f"@{html.escape(user.username)}" if user.username else "ندارد"

    card = (
        f"👤 <b>پروفایل و مدیریت کاربر</b>\n\n"
        f"👤 نام کاربر: <b>{full_name}</b>\n"
        f"🆔 شناسه کاربری: <code>{user.telegram_id}</code>\n"
        f"🏷 نام کاربری: {username_str}\n"
        f"📊 وضعیت حساب: <b>{status_str}</b>\n"
        f"🛡 وضعیت عضویت اجباری: <b>{exempt_str}</b>\n"
        f"📅 تاریخ عضویت: <code>{join_str}</code>\n"
        f"⏱ آخرین فعالیت: <code>{last_act_str}</code>\n\n"
        f"📥 سهمیه روزانه: <b>{user.daily_quota}</b>\n"
        f"🎁 سهمیه هدیه/دعوت: <b>{user.referral_quota}</b>\n"
        f"👥 زیرمجموعه‌های فعال: <b>{ref_count} نفر</b>\n"
        f"✅ دانلودهای موفق: <b>{user.total_downloads}</b>\n"
        f"❌ دانلودهای ناموفق: <b>{user.failed_downloads}</b>"
    )

    toggle_block_text = "🟢 رفع مسدودیت" if user.is_blocked else "⛔ مسدود کردن کاربر"
    toggle_exempt_text = "🛡 لغو معافیت ۵۰۰" if user.is_exempt_from_force_join else "🛡 اعطای معافیت ۵۰۰"

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="➕ ۵ سهمیه روزانه", callback_data=f"user_quota:{user.telegram_id}:+5:{page}:{order}"),
            InlineKeyboardButton(text="➖ ۵ سهمیه روزانه", callback_data=f"user_quota:{user.telegram_id}:-5:{page}:{order}")
        ],
        [
            InlineKeyboardButton(text="🎁 +۱۰ سهمیه هدیه", callback_data=f"user_bonus:{user.telegram_id}:+10:{page}:{order}"),
            InlineKeyboardButton(text=toggle_exempt_text, callback_data=f"user_exempt:{user.telegram_id}:{page}:{order}")
        ],
        [
            InlineKeyboardButton(text=toggle_block_text, callback_data=f"user_block:{user.telegram_id}:{page}:{order}")
        ],
        [
            InlineKeyboardButton(text=f"📋 بازگشت به لیست (صفحه {page})", callback_data=f"admin_users_list:{page}:{order}"),
            InlineKeyboardButton(text="🔍 جستجوی کاربر", callback_data="admin_user_search")
        ],
        [
            InlineKeyboardButton(text="👥 منوی کاربران", callback_data="admin_users"),
            InlineKeyboardButton(text="🏠 منوی اصلی ادمین", callback_data="admin_menu")
        ]
    ])
    return card, kb


# -------------------------------------------------------------
# 1. Main User Management Dashboard Menu
# -------------------------------------------------------------
@router.callback_query(F.data == "admin_users")
async def cb_admin_users(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    async with get_db_session() as session:
        overview = await crud.get_user_overview_stats(session)

    text = (
        "👥 <b>مدیریت و مشاهده کاربران</b>\n\n"
        "📊 <b>آمار و وضعیت کلی کاربران:</b>\n"
        f"• 👥 کل کاربران ثبت‌شده: <b>{overview['total']} نفر</b>\n"
        f"• 🟢 کاربران فعال امروز: <b>{overview['active_today']} نفر</b>\n"
        f"• ⛔ کاربران مسدود شده: <b>{overview['blocked']} نفر</b>\n"
        f"• 🛡 معاف از کانال‌های اجباری: <b>{overview['exempt']} نفر</b>\n\n"
        "👇 برای مشاهده فهرست کاربران یا جستجو، یکی از گزینه‌های زیر را لمس کنید:"
    )

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="📋 مشاهده لیست تمام کاربران", callback_data="admin_users_list:1:join_date")
        ],
        [
            InlineKeyboardButton(text="🔥 پردانلودترین کاربران", callback_data="admin_users_list:1:downloads"),
            InlineKeyboardButton(text="⚡ آخرین فعالیت‌ها", callback_data="admin_users_list:1:last_active")
        ],
        [
            InlineKeyboardButton(text="🔍 جستجوی کاربر (آیدی یا یوزرنیم)", callback_data="admin_user_search")
        ],
        [
            InlineKeyboardButton(text="🔙 بازگشت به پنل مدیریت", callback_data="admin_menu")
        ]
    ])
    await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")


# -------------------------------------------------------------
# 2. Paginated Users List View
# -------------------------------------------------------------
@router.callback_query(F.data.startswith("admin_users_list:"))
async def cb_admin_users_list(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    parts = callback.data.split(":")
    page = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 1
    order = parts[2] if len(parts) > 2 else "join_date"

    order_labels = {
        "join_date": "📅 جدیدترین عضویت",
        "downloads": "🔥 بیشترین دانلودها",
        "last_active": "⚡ آخرین فعالیت"
    }
    order_title = order_labels.get(order, "📅 جدیدترین عضویت")

    per_page = 6
    async with get_db_session() as session:
        users, total_users, total_pages = await crud.get_users_paginated(
            session=session,
            page=page,
            per_page=per_page,
            order_by=order
        )

    if not users:
        text = (
            "👥 <b>لیست کاربران ربات</b>\n\n"
            "هنوز هیچ کاربری در دیتابیس ثبت نشده است!"
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🔙 بازگشت به منو", callback_data="admin_users")
        ]])
        await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
        return

    lines = [
        f"📋 <b>لیست کاربران ربات</b> (صفحه <b>{page}</b> از <b>{total_pages}</b>)",
        f"🔢 کل کاربران: <b>{total_users} نفر</b> | مرتب‌سازی: <b>{order_title}</b>\n"
    ]

    user_buttons = []
    current_row = []

    for idx, u in enumerate(users, start=(page - 1) * per_page + 1):
        u_name = html.escape((u.first_name or u.username or 'کاربر').strip())[:14]
        u_handle = f"@{html.escape(u.username)}" if u.username else "بدون یوزرنیم"
        status_badge = "⛔ مسدود" if u.is_blocked else "🟢 فعال"
        join_date_fmt = u.join_date.strftime("%Y/%m/%d") if u.join_date else "-"
        
        lines.append(
            f"<b>{idx}.</b> 👤 <b>{u_name}</b> ({u_handle})\n"
            f"   🆔 <code>{u.telegram_id}</code> | 📥 دانلود: <b>{u.total_downloads}</b> | سهمیه: <b>{u.daily_quota}</b> | {status_badge}\n"
            f"   📅 عضویت: <code>{join_date_fmt}</code>\n"
        )

        btn_text = f"👤 {idx}. {u_name}"
        current_row.append(
            InlineKeyboardButton(text=btn_text, callback_data=f"user_view:{u.telegram_id}:{page}:{order}")
        )
        if len(current_row) == 2:
            user_buttons.append(current_row)
            current_row = []

    if current_row:
        user_buttons.append(current_row)

    # Navigation buttons
    nav_row = []
    if page > 1:
        nav_row.append(InlineKeyboardButton(text="◀️ قبلی", callback_data=f"admin_users_list:{page - 1}:{order}"))
    nav_row.append(InlineKeyboardButton(text=f"📄 {page} / {total_pages}", callback_data="noop"))
    if page < total_pages:
        nav_row.append(InlineKeyboardButton(text="بعدی ▶️", callback_data=f"admin_users_list:{page + 1}:{order}"))

    # Sorting options
    sort_row = []
    if order != "join_date":
        sort_row.append(InlineKeyboardButton(text="📅 عضویت", callback_data=f"admin_users_list:1:join_date"))
    if order != "downloads":
        sort_row.append(InlineKeyboardButton(text="🔥 دانلودها", callback_data=f"admin_users_list:1:downloads"))
    if order != "last_active":
        sort_row.append(InlineKeyboardButton(text="⚡ فعالیت", callback_data=f"admin_users_list:1:last_active"))

    keyboard_rows = [
        *user_buttons,
        nav_row,
        sort_row,
        [
            InlineKeyboardButton(text="🔍 جستجوی کاربر", callback_data="admin_user_search"),
            InlineKeyboardButton(text="👥 منوی کاربران", callback_data="admin_users")
        ],
        [
            InlineKeyboardButton(text="🏠 منوی اصلی ادمین", callback_data="admin_menu")
        ]
    ]

    kb = InlineKeyboardMarkup(inline_keyboard=keyboard_rows)
    await callback.message.edit_text("\n".join(lines), reply_markup=kb, parse_mode="HTML")


# -------------------------------------------------------------
# 3. User Details Profile View
# -------------------------------------------------------------
@router.callback_query(F.data.startswith("user_view:"))
async def cb_user_view(callback: CallbackQuery):
    parts = callback.data.split(":")
    user_id = int(parts[1])
    page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 1
    order = parts[3] if len(parts) > 3 else "join_date"

    async with get_db_session() as session:
        user = await crud.get_user_by_id(session, user_id)
        if not user:
            await callback.answer("❌ کاربر مورد نظر یافت نشد.", show_alert=True)
            return
        ref_count, _ = await crud.get_referral_stats(session, user.telegram_id)

    card, kb = _format_user_card(user, ref_count, page=page, order=order)
    await callback.message.edit_text(card, reply_markup=kb, parse_mode="HTML")


# -------------------------------------------------------------
# 4. User Search
# -------------------------------------------------------------
@router.callback_query(F.data == "admin_user_search")
async def cb_admin_user_search(callback: CallbackQuery, state: FSMContext):
    await state.set_state(UserSearchState.waiting_for_query)
    text = (
        "🔍 <b>جستجوی کاربر در سیستم</b>\n\n"
        "لطفاً <b>شناسه عددی (User ID)</b> یا <b>نام کاربری (@username)</b> یا <b>نام</b> کاربر را ارسال کنید:"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="📋 مشاهده لیست تمام کاربران", callback_data="admin_users_list:1:join_date")
        ],
        [
            InlineKeyboardButton(text="🔙 بازگشت به منوی کاربران", callback_data="admin_users")
        ]
    ])
    await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")


@router.message(UserSearchState.waiting_for_query, F.text)
async def process_user_search(message: Message, state: FSMContext):
    query = message.text.strip().lstrip('@')
    await state.clear()

    async with get_db_session() as session:
        users = await crud.search_users(session, query, limit=10)
        if not users:
            kb = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="🔍 جستجوی مجدد", callback_data="admin_user_search"),
                InlineKeyboardButton(text="📋 لیست کاربران", callback_data="admin_users_list:1:join_date")
            ], [
                InlineKeyboardButton(text="🔙 منوی اصلی ادمین", callback_data="admin_menu")
            ]])
            await message.answer("❌ کاربری با این مشخصات در ربات یافت نشد.", reply_markup=kb)
            return

        if len(users) == 1:
            user = users[0]
            ref_count, _ = await crud.get_referral_stats(session, user.telegram_id)
            card, kb = _format_user_card(user, ref_count, page=1, order="join_date")
            await message.answer(card, reply_markup=kb, parse_mode="HTML")
        else:
            # Multiple matches: show a selector list
            rows = []
            for u in users:
                name_display = html.escape((u.first_name or u.username or 'کاربر').strip())[:16]
                handle = f" (@{html.escape(u.username)})" if u.username else ""
                rows.append([
                    InlineKeyboardButton(
                        text=f"👤 {name_display}{handle} | {u.telegram_id}",
                        callback_data=f"user_view:{u.telegram_id}:1:join_date"
                    )
                ])
            rows.append([
                InlineKeyboardButton(text="📋 لیست کل کاربران", callback_data="admin_users_list:1:join_date"),
                InlineKeyboardButton(text="🔍 جستجوی دیگر", callback_data="admin_user_search")
            ])
            kb = InlineKeyboardMarkup(inline_keyboard=rows)
            await message.answer(
                f"🔎 <b>تعداد {len(users)} کاربر با مشخصات «{html.escape(query)}» پیدا شد:</b>\n"
                "جهت مدیریت، کاربر مورد نظر را انتخاب کنید:",
                reply_markup=kb,
                parse_mode="HTML"
            )


# -------------------------------------------------------------
# 5. User Action Handlers (Quota / Bonus / Exemption / Block)
# -------------------------------------------------------------
@router.callback_query(F.data.startswith("user_quota:"))
async def cb_user_quota(callback: CallbackQuery):
    parts = callback.data.split(":")
    user_id = int(parts[1])
    diff_val = int(parts[2])
    page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 1
    order = parts[4] if len(parts) > 4 else "join_date"

    async with get_db_session() as session:
        user = await crud.adjust_user_quota(session, user_id, daily_diff=diff_val)
        if not user:
            await callback.answer("کاربر یافت نشد.", show_alert=True)
            return
        ref_count, _ = await crud.get_referral_stats(session, user.telegram_id)

    action_sym = "افزایش" if diff_val > 0 else "کاهش"
    await callback.answer(f"✅ سهمیه روزانه کاربر {action_sym} یافت (سهمیه جدید: {user.daily_quota})", show_alert=True)
    card, kb = _format_user_card(user, ref_count, page=page, order=order)
    try:
        await callback.message.edit_text(card, reply_markup=kb, parse_mode="HTML")
    except Exception:
        pass


@router.callback_query(F.data.startswith("user_bonus:"))
async def cb_user_bonus(callback: CallbackQuery):
    parts = callback.data.split(":")
    user_id = int(parts[1])
    diff_val = int(parts[2])
    page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 1
    order = parts[4] if len(parts) > 4 else "join_date"

    async with get_db_session() as session:
        user = await crud.adjust_user_quota(session, user_id, referral_diff=diff_val)
        if not user:
            await callback.answer("کاربر یافت نشد.", show_alert=True)
            return
        ref_count, _ = await crud.get_referral_stats(session, user.telegram_id)

    await callback.answer(f"🎁 سهمیه هدیه کاربر افزایش یافت (سهمیه هدیه جدید: {user.referral_quota})", show_alert=True)
    card, kb = _format_user_card(user, ref_count, page=page, order=order)
    try:
        await callback.message.edit_text(card, reply_markup=kb, parse_mode="HTML")
    except Exception:
        pass


@router.callback_query(F.data.startswith("user_exempt:"))
async def cb_user_exempt(callback: CallbackQuery):
    parts = callback.data.split(":")
    user_id = int(parts[1])
    page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 1
    order = parts[3] if len(parts) > 3 else "join_date"

    async with get_db_session() as session:
        user = await crud.get_user_by_id(session, user_id)
        if not user:
            await callback.answer("کاربر یافت نشد.", show_alert=True)
            return
        new_state = not user.is_exempt_from_force_join
        await crud.set_user_force_join_exemption(session, user_id, new_state)
        user.is_exempt_from_force_join = new_state
        ref_count, _ = await crud.get_referral_stats(session, user.telegram_id)

    action_text = "معاف شد" if new_state else "از حالت معاف خارج شد"
    await callback.answer(f"🛡 وضعیت معافیت تغییر کرد: کاربر {action_text}.", show_alert=True)
    card, kb = _format_user_card(user, ref_count, page=page, order=order)
    try:
        await callback.message.edit_text(card, reply_markup=kb, parse_mode="HTML")
    except Exception:
        pass


@router.callback_query(F.data.startswith("user_block:"))
async def cb_user_block(callback: CallbackQuery):
    parts = callback.data.split(":")
    user_id = int(parts[1])
    page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 1
    order = parts[3] if len(parts) > 3 else "join_date"

    async with get_db_session() as session:
        user = await crud.get_user_by_id(session, user_id)
        if not user:
            await callback.answer("کاربر یافت نشد.", show_alert=True)
            return
        new_state = not user.is_blocked
        await crud.set_user_block(session, user_id, new_state)
        user.is_blocked = new_state
        ref_count, _ = await crud.get_referral_stats(session, user.telegram_id)

    action_text = "مسدود گردید" if new_state else "رفع مسدودیت شد"
    await callback.answer(f"کاربر با موفقیت {action_text}.", show_alert=True)
    card, kb = _format_user_card(user, ref_count, page=page, order=order)
    try:
        await callback.message.edit_text(card, reply_markup=kb, parse_mode="HTML")
    except Exception:
        pass
