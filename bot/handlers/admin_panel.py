import psutil
from datetime import datetime
from aiogram import Router, F, Bot
from aiogram.filters import Command
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton,
    FSInputFile, ReplyKeyboardRemove
)
from aiogram.fsm.context import FSMContext

from bot.config import settings
from bot.database.session import get_db_session
from bot.database import crud
from bot.utils.keyboards import (
    get_admin_main_keyboard, get_admin_hub_keyboard, get_main_keyboard, ikb_btn
)
from bot.utils.telegram_helpers import safe_answer, safe_md
from bot.queue.manager import queue_manager
from bot.downloader.account_pool import account_pool
from bot.services.cleanup import cleanup_service, get_downloads_dir_stats

router = Router(name="admin_panel_router")

# Filter to only allow configured admins
def is_admin_filter(event) -> bool:
    user = event.from_user
    return user is not None and settings.is_admin(user.id)

router.message.filter(is_admin_filter)
router.callback_query.filter(is_admin_filter)


async def get_dashboard_text() -> str:
    async with get_db_session() as session:
        stats = await crud.get_dashboard_stats(session)
        pstats = await crud.get_platform_stats(session)

    # Server hardware metrics
    cpu_usage = psutil.cpu_percent(interval=0.1)
    ram = psutil.virtual_memory()
    disk = psutil.disk_usage('/')

    queue_size = queue_manager.queue.qsize()
    active_jobs = len(queue_manager.active_jobs)
    worker_count = len(queue_manager.workers)

    size_mb = stats['total_bytes'] / (1024 * 1024)
    size_str = f"{size_mb:.1f} MB" if size_mb < 1024 else f"{(size_mb/1024):.2f} GB"

    pc = pstats["counts"]
    pp = pstats["percentages"]

    return (
        "📊 **داشبورد آمار و وضعیت سیستم**\n\n"
        "👥 **آمار کاربران:**\n"
        f"• کل کاربران: **{stats['total_users']}**\n"
        f"• کاربران جدید امروز: **{stats['today_users']}**\n"
        f"• کاربران فعال امروز: **{stats['active_today']}**\n"
        f"• کل دعوت‌های موفق: **{stats['total_referrals']}**\n\n"
        "📥 **آمار دانلودها:**\n"
        f"• مجموع دانلودها: **{stats['total_downloads']}**\n"
        f"• دانلودهای امروز: **{stats['today_downloads']}**\n"
        f"• موفق: **{stats['success_downloads']}** | ناموفق: **{stats['failed_downloads']}**\n"
        f"• حجم کل پردازش‌شده: **{size_str}**\n\n"
        "🌐 **سهم پلتفرم‌ها:**\n"
        f"• 📸 اینستا: **{pc['instagram']}** ({pp['instagram']}%) | 🎵 تیک‌تاک: **{pc['tiktok']}** ({pp['tiktok']}%)\n"
        f"• 🎧 اسپاتیفای: **{pc['spotify']}** ({pp['spotify']}%) | ☁️ ساندکلود: **{pc['soundcloud']}** ({pp['soundcloud']}%)\n"
        f"• 📌 پینترست: **{pc['pinterest']}** ({pp['pinterest']}%) | 👽 ردیت: **{pc['reddit']}** ({pp['reddit']}%)\n\n"
        "⚡ **وضعیت صف و ورکرها:**\n"
        f"• تعداد کارگران فعال: **{worker_count}**\n"
        f"• در صف انتظار: **{queue_size}**\n"
        f"• در حال پردازش لحظه‌ای: **{active_jobs}**\n\n"
        "🖥️ **منابع سرور:**\n"
        f"• پردازنده (CPU): **{cpu_usage}%**\n"
        f"• حافظه رم (RAM): **{ram.percent}%** ({ram.used // (1024*1024)}MB / {ram.total // (1024*1024)}MB)\n"
        f"• فضای دیسک: **{disk.percent}%**"
    )


def get_monitoring_text() -> str:
    cpu = psutil.cpu_percent(interval=0.1)
    ram = psutil.virtual_memory()
    disk = psutil.disk_usage('/')
    tmp_count, tmp_bytes = get_downloads_dir_stats()
    tmp_mb = tmp_bytes / (1024 * 1024)
    last_clean = (
        f"{cleanup_service.last_run_at.strftime('%H:%M:%S')} ({cleanup_service.last_removed_count} مورد)"
        if cleanup_service.last_run_at else "هنوز اجرا نشده"
    )
    return (
        "🖥️ **وضعیت سرویس‌ها و مانیتورینگ سرور:**\n\n"
        "🟢 **Telegram Bot:** در حال اجرا (Active)\n"
        "🟢 **Database:** متصل و آنلاین (SQLite)\n"
        f"🟢 **Queue Manager:** {len(queue_manager.workers)} ورکر آنلاین\n"
        f"🟢 **Auto Cleanup:** فعال • آخرین پاک‌سازی: {last_clean}\n\n"
        "📊 **اطلاعات سیستم سرور:**\n"
        f"• پردازنده: {cpu}%\n"
        f"• رم در دسترس: {ram.available // (1024*1024)} MB\n"
        f"• مصرف رم: {ram.percent}%\n"
        f"• فضای آزاد دیسک: {disk.free // (1024*1024*1024)} GB\n"
        f"• فایل‌های موقت دانلود: {tmp_count} مورد ({tmp_mb:.1f} MB)\n"
        f"• کارهای در صف دانلود: {queue_manager.queue.qsize()}"
    )


@router.message(F.text.in_({"👑 پنل مدیریت", "👑 بازگشت به پنل مدیریت"}))
@router.message(Command("admin"))
async def cmd_admin(message: Message, state: FSMContext):
    await state.clear()
    # Remove any lingering bottom reply keyboard so the admin panel stays 100% clean glass
    rm_msg = await message.answer("👑 در حال باز کردن پنل شیشه‌ای مدیریت...", reply_markup=ReplyKeyboardRemove())
    try:
        await rm_msg.delete()
    except Exception:
        pass
    await message.answer(
        "👑 **پنل مدیریت ربات دانلودچی**\n\n"
        "بخش مورد نظر را از منوی زیر انتخاب کنید:",
        reply_markup=get_admin_main_keyboard(),
        parse_mode="Markdown"
    )


@router.callback_query(F.data == "admin_menu")
async def cb_admin_menu(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.edit_text(
        "👑 **پنل مدیریت ربات دانلودچی**\n\n"
        "بخش مورد نظر را از منوی زیر انتخاب کنید:",
        reply_markup=get_admin_main_keyboard(),
        parse_mode="Markdown"
    )


_HUB_TITLES = {
    "users": "👥 **مدیریت کاربران و گروه‌ها**\n\nیکی از بخش‌های زیر را انتخاب کنید:",
    "comms": "💬 **پیام‌رسانی و پشتیبانی**\n\nیکی از بخش‌های زیر را انتخاب کنید:",
    "settings": "⚙️ **تنظیمات ربات و پلتفرم‌ها**\n\nیکی از بخش‌های زیر را انتخاب کنید:",
    "system": "🛠 **سیستم، آرشیو و سرور**\n\nیکی از بخش‌های زیر را انتخاب کنید:",
}


@router.callback_query(F.data.in_({"admin_hub_users", "admin_hub_comms", "admin_hub_settings", "admin_hub_system"}))
async def cb_admin_hub(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    hub = callback.data.replace("admin_hub_", "", 1)
    await callback.message.edit_text(
        _HUB_TITLES[hub],
        reply_markup=get_admin_hub_keyboard(hub),
        parse_mode="Markdown"
    )
    await callback.answer()


@router.callback_query(F.data == "admin_switch_user")
async def cb_admin_switch_user(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    try:
        await callback.message.delete()
    except Exception:
        pass
    await callback.message.answer(
        "👤 **حالت کاربری فعال شد.**\n\n"
        "حالا می‌توانید ربات را مثل کاربران عادی تست کنید.\n"
        "برای بازگشت به پنل شیشه‌ای ادمین، `/admin` یا دکمه زیر را بزنید.",
        reply_markup=get_main_keyboard(is_admin=True),
        parse_mode="Markdown"
    )
    await callback.answer()


@router.callback_query(F.data == "admin_dashboard")
async def cb_admin_dashboard(callback: CallbackQuery):
    text = await get_dashboard_text()
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔄 بروزرسانی", callback_data="admin_dashboard")],
        [InlineKeyboardButton(text="🔙 بازگشت به منوی اصلی", callback_data="admin_menu")]
    ])
    await callback.message.edit_text(text, reply_markup=kb, parse_mode="Markdown")


@router.message(F.text == "📊 داشبورد و آمار")
async def btn_admin_dashboard(message: Message):
    text = await get_dashboard_text()
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔄 بروزرسانی", callback_data="admin_dashboard")],
        [InlineKeyboardButton(text="🔙 منوی اصلی", callback_data="admin_menu")]
    ])
    await message.answer(text, reply_markup=kb, parse_mode="Markdown")


@router.message(F.text == "🖥️ وضعیت سرور")
async def btn_admin_monitoring(message: Message):
    text = get_monitoring_text()
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [ikb_btn(text="🧹 پاک‌سازی فایل‌های موقت", callback_data="admin_cleanup_now", style="success")],
        [ikb_btn(text="🔄 تازه‌سازی", callback_data="admin_monitoring", style="primary")],
        [ikb_btn(text="🔙 بازگشت", callback_data="admin_menu")]
    ])
    await message.answer(text, reply_markup=kb, parse_mode="Markdown")


@router.message(F.text == "👥 مدیریت کاربران")
async def btn_admin_users(message: Message, state: FSMContext):
    from bot.handlers.admin_users import UserSearchState
    await state.set_state(UserSearchState.waiting_for_query)
    text = (
        "👥 **مدیریت کاربران**\n\n"
        "لطفاً شناسه عددی (User ID) یا نام کاربری (@username) کاربر مورد نظر را ارسال کنید:"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🔙 بازگشت به منو", callback_data="admin_menu")
    ]])
    await message.answer(text, reply_markup=kb, parse_mode="Markdown")


@router.message(F.text == "📢 ارسال همگانی")
async def btn_admin_broadcast(message: Message, state: FSMContext):
    from bot.handlers.admin_broadcast import BroadcastState
    await state.set_state(BroadcastState.waiting_for_content)
    text = (
        "📢 **ارسال همگانی پیام (Broadcast)**\n\n"
        "لطفاً پیام متنی، عکس، ویدیو، وویس یا پیام فورواردشده خود را ارسال کنید تا برای تمامی کاربران فرستاده شود:\n\n"
        "(برای انصراف، کلمه /cancel را ارسال کنید)"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="❌ انصراف", callback_data="admin_menu")
    ]])
    await message.answer(text, reply_markup=kb, parse_mode="Markdown")


@router.message(F.text == "📢 کانال‌های اجباری")
async def btn_admin_channels(message: Message):
    async with get_db_session() as session:
        channels = await crud.get_active_channels(session)

    lines = ["📢 **کانال‌های عضویت اجباری (اسپانسر):**\n"]
    buttons = []

    if not channels:
        lines.append("در حال حاضر هیچ کانال اجباری ثبت نشده است.")
    else:
        for idx, ch in enumerate(channels, 1):
            lines.append(f"{idx}. {safe_md(ch.title)} (`{ch.channel_id}`)\n   🔗 {ch.invite_link}")
            buttons.append([
                InlineKeyboardButton(text=f"❌ حذف #{idx} ({ch.title[:15]})", callback_data=f"del_channel:{ch.channel_id}")
            ])

    buttons.append([InlineKeyboardButton(text="➕ افزودن کانال جدید", callback_data="add_channel")])
    buttons.append([InlineKeyboardButton(text="🔙 بازگشت به منوی اصلی", callback_data="admin_menu")])

    await safe_answer(message, "\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


@router.message(F.text == "💬 تیکت‌های پشتیبانی")
async def btn_admin_tickets(message: Message):
    async with get_db_session() as session:
        tickets = await crud.get_open_support_tickets(session, limit=10)

    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🔙 بازگشت به منو", callback_data="admin_menu")
    ]])

    if not tickets:
        await message.answer("💬 هیچ تیکت پشتیبانی باز و در انتظاری وجود ندارد.", reply_markup=kb)
        return

    lines = ["📩 **فهرست تیکت‌های پشتیبانی باز:**\n"]
    buttons = []

    for t in tickets:
        date_str = t.created_at.strftime("%Y/%m/%d %H:%M") if t.created_at else "-"
        preview = (t.text[:35] + "...") if len(t.text) > 35 else t.text
        lines.append(f"• #{t.id} از کاربر `{t.user_id}` ({date_str}):\n  _{safe_md(preview)}_\n")
        buttons.append([
            InlineKeyboardButton(text=f"✍️ پاسخ به تیکت #{t.id}", callback_data=f"reply_ticket:{t.id}")
        ])

    buttons.append([InlineKeyboardButton(text="🔙 بازگشت به منوی اصلی", callback_data="admin_menu")])
    await safe_answer(message, "\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


@router.message(F.text == "🍪 اکانت‌ها و کوکی‌ها")
async def btn_admin_cookies(message: Message):
    summary = account_pool.get_status_summary()

    lines = [
        "🍪 **مدیریت استخر اکانت‌ها و کوکی‌های اینستاگرام**\n",
        f"📁 کل فایل‌های کوکی: **{summary['total_accounts']} اکانت**",
        f"🟢 آماده و فعال: **{summary['healthy_accounts']}**",
        f"⏳ دارای محدودیت ساعتی (استراحت): **{summary['cooldown_accounts']}**",
        f"🔴 غیرفعال / نیازمند لاگین: **{summary.get('disabled_accounts', 0)}**\n",
        "⏱ **وضعیت ضد بن:**",
        f"• تاخیر تصادفی انسانی: **{settings.ANTI_BAN_MIN_JITTER} تا {settings.ANTI_BAN_MAX_JITTER} ثانیه**",
        "• زمان استراحت در ریت‌لیمیت ساعتی: **۳۰ دقیقه**\n"
    ]

    buttons = [
        [InlineKeyboardButton(text="➕ افزودن کوکی جدید", callback_data="cookie_add")],
        [InlineKeyboardButton(text="🔄 بازنشانی وضعیت استراحت همه", callback_data="cookie_reset_cooldowns")],
        [InlineKeyboardButton(text="🔙 بازگشت به منوی اصلی", callback_data="admin_menu")]
    ]
    await message.answer("\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons), parse_mode="Markdown")


@router.message(F.text == "⚙️ تنظیمات سهمیه")
async def btn_admin_quota_settings(message: Message):
    async with get_db_session() as session:
        quota = await crud.get_system_setting(session, "default_daily_quota", settings.DEFAULT_DAILY_QUOTA)
        reward = await crud.get_system_setting(session, "referral_reward", settings.DEFAULT_REFERRAL_REWARD)
        free_repeat = await crud.get_system_setting(session, "free_repeat_downloads_same_day", settings.FREE_REPEAT_DOWNLOADS_SAME_DAY)
        is_free_repeat = str(free_repeat).lower() in ("true", "1", "yes")

    repeat_badge = "🟢 رایگان (بدون کسر سهمیه)" if is_free_repeat else "🔴 پولی (کسر مجدد سهمیه)"
    repeat_btn_text = "🔴 تغییر به: کسر سهمیه مجدد" if is_free_repeat else "🟢 تغییر به: رایگان بودن دانلود مجدد"

    text = (
        "⚙️ **تنظیمات سهمیه دانلود و پاداش دعوت:**\n\n"
        f"📥 سهمیه دانلود روزانه هر کاربر جدید: **{quota} دانلود**\n"
        f"🎁 پاداش دائمی دعوت هر زیرمجموعه: **{reward} دانلود روزانه**\n"
        f"🔄 دانلود مجدد همان لینک در همان روز: **{repeat_badge}**"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✏️ تغییر سهمیه روزانه", callback_data="set_daily_quota"),
            InlineKeyboardButton(text="✏️ تغییر پاداش دعوت", callback_data="set_ref_reward")
        ],
        [
            InlineKeyboardButton(text=repeat_btn_text, callback_data="toggle_free_repeat")
        ],
        [
            InlineKeyboardButton(text="🔙 بازگشت به منوی اصلی", callback_data="admin_menu")
        ]
    ])
    await message.answer(text, reply_markup=kb, parse_mode="Markdown")


@router.message(F.text == "📦 پشتیبان‌گیری سریع")
async def btn_admin_quick_backup(message: Message):
    wait_msg = await message.answer("⏳ در حال تهیه فایل پشتیبان کامل از دیتابیس و تمام کوکی‌ها...")
    try:
        from bot.services.backup import create_backup_zip
        zip_path = create_backup_zip()
        doc = FSInputFile(str(zip_path), filename=zip_path.name)
        size_kb = zip_path.stat().st_size / 1024
        now_str = datetime.now().strftime('%Y/%m/%d %H:%M:%S')
        caption = (
            "📦 **فایل پشتیبان کامل ربات دانلودچی (Backup)**\n\n"
            f"📅 زمان تهیه: `{now_str}`\n"
            f"💾 حجم فایل: **{size_kb:.1f} KB**\n\n"
            "✅ شامل کلیه کاربران، تنظیمات، آمار، کش و فایل‌های کوکی اکانت‌ها."
        )
        await message.answer_document(doc, caption=caption, parse_mode="Markdown")
        await wait_msg.delete()
    except Exception as e:
        await wait_msg.edit_text(f"❌ خطا در تهیه فایل پشتیبان: {e}")


@router.message(F.text == "🔄 رفتن به حالت کاربر (تست دانلود)")
async def btn_switch_to_user_mode(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(
        "🔄 **شما وارد حالت کاربری شدید.**\n\n"
        "کیبورد عادی ربات برای شما فعال شد تا بتوانید مانند کاربران عادی تمام قابلیت‌ها را تست کنید.\n\n"
        "👈 برای بازگشت به پنل مدیریت در هر زمان، دکمه **«👑 بازگشت به پنل مدیریت»** در بالای کیبورد را لمس فرمایید.",
        reply_markup=get_main_keyboard(is_admin=True),
        parse_mode="Markdown"
    )


@router.callback_query(F.data == "admin_monitoring")
async def cb_admin_monitoring(callback: CallbackQuery):
    text = get_monitoring_text()
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [ikb_btn(text="🧹 پاک‌سازی فایل‌های موقت", callback_data="admin_cleanup_now", style="success")],
        [ikb_btn(text="🔄 تازه‌سازی", callback_data="admin_monitoring", style="primary")],
        [ikb_btn(text="🔙 بازگشت", callback_data="admin_menu")]
    ])
    await callback.message.edit_text(text, reply_markup=kb, parse_mode="Markdown")


@router.callback_query(F.data == "admin_cleanup_now")
async def cb_admin_cleanup_now(callback: CallbackQuery):
    # Safe sweep: skip files younger than 60s when active jobs exist, else remove older than 5s
    max_age = 300 if queue_manager.get_active_downloading_count() > 0 else 60
    removed, freed = await cleanup_service.run_once(max_age_seconds=max_age)
    await callback.answer(
        f"🧹 پاک‌سازی انجام شد: {removed} مورد حذف ({freed / (1024 * 1024):.2f} MB آزاد شد).",
        show_alert=True
    )
    await cb_admin_monitoring(callback)


@router.callback_query(F.data == "admin_daily_report")
async def cb_admin_daily_report(callback: CallbackQuery, bot: Bot):
    await callback.answer("⏳ در حال آماده‌سازی گزارش...")
    from bot.services.daily_report import daily_report_service
    await daily_report_service.send_daily_report(bot=bot, target_chat_id=callback.message.chat.id)


@router.callback_query(F.data == "admin_close")
async def cb_admin_close(callback: CallbackQuery):
    await callback.message.delete()

