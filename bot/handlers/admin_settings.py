from aiogram import Router, F
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup

from bot.config import settings
from bot.database.session import get_db_session
from bot.database import crud

router = Router(name="admin_settings_router")

def is_admin_filter(event) -> bool:
    user = event.from_user
    return user is not None and settings.is_admin(user.id)

router.message.filter(is_admin_filter)
router.callback_query.filter(is_admin_filter)

class SettingsState(StatesGroup):
    waiting_for_daily_quota = State()
    waiting_for_referral_reward = State()
    waiting_for_new_channel = State()
    waiting_for_story_quota = State()
    waiting_for_max_story_profiles = State()
    waiting_for_story_monitor_quota = State()
    waiting_for_max_monitored_profiles = State()

# ------------------------------------------------------------------
# Quota & Bot Settings
# ------------------------------------------------------------------
@router.callback_query(F.data == "admin_quota_settings")
async def cb_admin_quota_settings(callback: CallbackQuery):
    async with get_db_session() as session:
        free_repeat = await crud.get_system_setting(
            session, "free_repeat_downloads_same_day", settings.FREE_REPEAT_DOWNLOADS_SAME_DAY
        )
        is_free_repeat = str(free_repeat).lower() in ("true", "1", "yes")

    repeat_badge = "🟢 رایگان (بدون کسر سهمیه)" if is_free_repeat else "🔴 پولی (کسر مجدد سهمیه)"
    repeat_btn_text = "🔴 تغییر به: کسر سهمیه مجدد" if is_free_repeat else "🟢 تغییر به: رایگان بودن دانلود مجدد"
    local_api_badge = f"🟢 سرور محلی ({settings.LOCAL_BOT_API_URL} - سقف ۲ گیگابایت)" if settings.LOCAL_BOT_API_URL else "⚪ سرور ابری تلگرام (سقف استاندارد ۵۰ مگابایت)"

    text = (
        "⚙️ **تنظیمات سهمیه و دانلود:**\n\n"
        f"📥 سهمیه دانلود روزانه کاربران: **{settings.DEFAULT_DAILY_QUOTA} دانلود**\n"
        f"🎁 پاداش هر دعوت موفق (ریفرال): **+{settings.DEFAULT_REFERRAL_REWARD} دانلود**\n"
        f"🔄 دانلود مجدد همان لینک در همان روز: **{repeat_badge}**\n"
        f"🏢 دانلود در گروه‌ها: **{'فعال' if settings.ALLOW_GROUP_DOWNLOADS else 'غیرفعال'}**\n"
        f"⏱ ساعت ریست سهمیه روزانه: **ساعت {settings.DAILY_RESET_HOUR}:00**\n"
        f"🖥 سرور آپلود تلگرام: **{local_api_badge}**"
    )

    group_btn_text = "🔴 غیرفعال‌سازی در گروه‌ها" if settings.ALLOW_GROUP_DOWNLOADS else "🟢 فعال‌سازی در گروه‌ها"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✏️ تغییر سهمیه روزانه", callback_data="set_daily_quota"),
            InlineKeyboardButton(text="✏️ تغییر پاداش دعوت", callback_data="set_ref_reward")
        ],
        [
            InlineKeyboardButton(text=repeat_btn_text, callback_data="toggle_free_repeat")
        ],
        [
            InlineKeyboardButton(text=group_btn_text, callback_data="toggle_group_downloads")
        ],
        [
            InlineKeyboardButton(text="🔙 بازگشت به منوی اصلی", callback_data="admin_menu")
        ]
    ])
    await callback.message.edit_text(text, reply_markup=kb)


@router.callback_query(F.data == "toggle_free_repeat")
async def cb_toggle_free_repeat(callback: CallbackQuery):
    async with get_db_session() as session:
        current = await crud.get_system_setting(
            session, "free_repeat_downloads_same_day", settings.FREE_REPEAT_DOWNLOADS_SAME_DAY
        )
        current_bool = str(current).lower() in ("true", "1", "yes")
        new_bool = not current_bool
        settings.FREE_REPEAT_DOWNLOADS_SAME_DAY = new_bool
        await crud.set_system_setting(
            session,
            "free_repeat_downloads_same_day",
            new_bool,
            "دانلود مجدد همان لینک در همان روز رایگان باشد"
        )
        await crud.log_admin_action(
            session,
            callback.from_user.id,
            "toggle_free_repeat_downloads",
            f"Set to {new_bool}"
        )
    await callback.answer(f"✅ وضعیت دانلود مجدد روزانه به {'رایگان' if new_bool else 'پولی'} تغییر یافت.")
    await cb_admin_quota_settings(callback)


@router.callback_query(F.data == "set_daily_quota")
async def cb_set_daily_quota(callback: CallbackQuery, state: FSMContext):
    await state.set_state(SettingsState.waiting_for_daily_quota)
    await callback.message.edit_text(
        "📥 لطفاً عدد سهمیه روزانه جدید را ارسال کنید (مثلاً: 5):",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="❌ انصراف", callback_data="admin_quota_settings")
        ]])
    )


@router.message(SettingsState.waiting_for_daily_quota, F.text)
async def process_new_daily_quota(message: Message, state: FSMContext):
    if not message.text.isdigit() or int(message.text) <= 0:
        await message.answer("⚠️ لطفاً یک عدد صحیح مثبت ارسال کنید.")
        return
    new_val = int(message.text)
    settings.DEFAULT_DAILY_QUOTA = new_val
    await state.clear()
    await message.answer(f"✅ سهمیه روزانه با موفقیت به {new_val} دانلود تغییر یافت.")


@router.callback_query(F.data == "set_ref_reward")
async def cb_set_ref_reward(callback: CallbackQuery, state: FSMContext):
    await state.set_state(SettingsState.waiting_for_referral_reward)
    await callback.message.edit_text(
        "🎁 لطفاً عدد پاداش دعوت جدید را ارسال کنید (مثلاً: 5):",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="❌ انصراف", callback_data="admin_quota_settings")
        ]])
    )


@router.message(SettingsState.waiting_for_referral_reward, F.text)
async def process_new_ref_reward(message: Message, state: FSMContext):
    if not message.text.isdigit() or int(message.text) <= 0:
        await message.answer("⚠️ لطفاً یک عدد صحیح مثبت ارسال کنید.")
        return
    new_val = int(message.text)
    settings.DEFAULT_REFERRAL_REWARD = new_val
    await state.clear()
    await message.answer(f"✅ پاداش هر دعوت با موفقیت به {new_val} تغییر یافت.")


@router.callback_query(F.data == "toggle_group_downloads")
async def cb_toggle_group_downloads(callback: CallbackQuery):
    settings.ALLOW_GROUP_DOWNLOADS = not settings.ALLOW_GROUP_DOWNLOADS
    await cb_admin_quota_settings(callback)


# ------------------------------------------------------------------
# Mandatory Channels (Force-Join)
# ------------------------------------------------------------------
@router.callback_query(F.data == "admin_channels")
async def cb_admin_channels(callback: CallbackQuery):
    async with get_db_session() as session:
        channels = await crud.get_active_channels(session)

    lines = ["📢 **کانال‌های عضویت اجباری (اسپانسر):**\n"]
    buttons = []

    if not channels:
        lines.append("در حال حاضر هیچ کانال اجباری ثبت نشده است.")
    else:
        for idx, ch in enumerate(channels, 1):
            lines.append(f"{idx}. {ch.title} (`{ch.channel_id}`)\n   🔗 {ch.invite_link}")
            buttons.append([
                InlineKeyboardButton(text=f"❌ حذف #{idx} ({ch.title[:15]})", callback_data=f"del_channel:{ch.channel_id}")
            ])

    buttons.append([InlineKeyboardButton(text="➕ افزودن کانال جدید", callback_data="add_channel")])
    buttons.append([InlineKeyboardButton(text="🔙 بازگشت به منوی اصلی", callback_data="admin_menu")])

    await callback.message.edit_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


@router.callback_query(F.data == "add_channel")
async def cb_add_channel(callback: CallbackQuery, state: FSMContext):
    await state.set_state(SettingsState.waiting_for_new_channel)
    text = (
        "➕ **افزودن کانال اجباری**\n\n"
        "لطفاً اطلاعات کانال را دقیقاً به شکل زیر با علامت `|` ارسال کنید:\n\n"
        "`شناسه عددی کانال | عنوان کانال | لینک عضویت | آیدی کانال`\n\n"
        "مثال:\n"
        "`-1001234567890 | کانال رسمی ما | https://t.me/example | @example`\n\n"
        "💡 نکته: ربات باید در کانال عضو و ادمین باشد تا بتواند عضویت کاربران را بررسی کند."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="❌ انصراف", callback_data="admin_channels")
    ]])
    await callback.message.edit_text(text, reply_markup=kb)


@router.message(SettingsState.waiting_for_new_channel, F.text)
async def process_new_channel(message: Message, state: FSMContext):
    parts = [p.strip() for p in message.text.split("|")]
    if len(parts) < 3:
        await message.answer(
            "⚠️ فرمت وارد شده ناقص است. لطفاً حداقل ۳ بخش اول را ارسال کنید:\n"
            "`شناسه عددی | عنوان کانال | لینک دعوت`"
        )
        return

    try:
        channel_id = int(parts[0])
        title = parts[1]
        invite_link = parts[2]
        username = parts[3] if len(parts) > 3 else None

        async with get_db_session() as session:
            await crud.add_mandatory_channel(
                session=session,
                channel_id=channel_id,
                title=title,
                invite_link=invite_link,
                username=username
            )

        await state.clear()
        await message.answer(f"✅ کانال «{title}» با موفقیت به کانال‌های عضویت اجباری اضافه گردید.")
    except ValueError:
        await message.answer("⚠️ شناسه عددی کانال باید یک عدد باشد (مثلاً `-1001234567890`).")


@router.callback_query(F.data.startswith("del_channel:"))
async def cb_del_channel(callback: CallbackQuery):
    channel_id = int(callback.data.split(":")[1])
    async with get_db_session() as session:
        await crud.remove_mandatory_channel(session, channel_id)
    await callback.answer("کانال با موفقیت حذف شد.", show_alert=True)
    await cb_admin_channels(callback)


# ------------------------------------------------------------------
# Story & Monitoring Settings
# ------------------------------------------------------------------
@router.callback_query(F.data == "admin_story_settings")
async def cb_admin_story_settings(callback: CallbackQuery):
    async with get_db_session() as session:
        dyn = await crud.get_dynamic_story_settings(session)
        stats = await crud.get_story_monitoring_stats(session)

    text = (
        "🎬 **تنظیمات استوری و مانیتورینگ اینستاگرام:**\n\n"
        f"💰 سهمیه کسر شده برای مشاهده استوری: **{dyn['story_quota_cost']} سهمیه**\n"
        f"🎯 سقف مجاز پیج‌های مختلف در روز: **{dyn['max_story_profiles_per_day']} پیج**\n"
        f"🔔 سهمیه فعال‌سازی مانیتورینگ: **{dyn['story_monitor_quota_cost']} سهمیه**\n"
        f"📌 سقف پیج‌های مانیتور هر کاربر: **{dyn['max_monitored_profiles_per_user']} پیج**\n\n"
        "📊 **آمار مانیتورینگ در سیستم:**\n"
        f"• کل پیج‌های مانیتور شده: **{stats['distinct_targets']} پیج**\n"
        f"• تعداد اشتراک‌های فعال: **{stats['total_monitors']} مورد**\n"
        f"• کاربران فعال در مانیتور: **{stats['distinct_users']} کاربر**"
    )

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="👀 مشاهده پیج‌ها و کاربران مانیتور شده", callback_data="admin_story_monitors")
        ],
        [
            InlineKeyboardButton(text="✏️ سهمیه مشاهده استوری", callback_data="set_story_quota"),
            InlineKeyboardButton(text="✏️ سقف پیج‌های روزانه", callback_data="set_max_story_profiles")
        ],
        [
            InlineKeyboardButton(text="✏️ سهمیه مانیتورینگ", callback_data="set_story_monitor_quota"),
            InlineKeyboardButton(text="✏️ سقف پیج‌های مانیتور", callback_data="set_max_monitored_profiles")
        ],
        [
            InlineKeyboardButton(text="🔙 بازگشت به منوی اصلی", callback_data="admin_menu")
        ]
    ])
    await callback.message.edit_text(text, reply_markup=kb)


@router.callback_query(F.data == "set_story_quota")
async def cb_set_story_quota(callback: CallbackQuery, state: FSMContext):
    await state.set_state(SettingsState.waiting_for_story_quota)
    await callback.message.edit_text(
        "💰 لطفاً میزان سهمیه کسر شده برای مشاهده استوری هر پیج را ارسال کنید (مثلاً: 2):",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="❌ انصراف", callback_data="admin_story_settings")
        ]])
    )


@router.message(SettingsState.waiting_for_story_quota, F.text)
async def process_new_story_quota(message: Message, state: FSMContext):
    if not message.text.isdigit() or int(message.text) <= 0:
        await message.answer("⚠️ لطفاً یک عدد صحیح مثبت ارسال کنید.")
        return
    val = int(message.text)
    settings.STORY_QUOTA_COST = val
    async with get_db_session() as session:
        await crud.set_system_setting(session, "story_quota_cost", val, "سهمیه مشاهده استوری هر پیج")
        await crud.log_admin_action(session, message.from_user.id, "set_story_quota_cost", f"New value: {val}")
    await state.clear()
    await message.answer(f"✅ سهمیه مشاهده استوری با موفقیت به {val} سهمیه تغییر یافت.")


@router.callback_query(F.data == "set_max_story_profiles")
async def cb_set_max_story_profiles(callback: CallbackQuery, state: FSMContext):
    await state.set_state(SettingsState.waiting_for_max_story_profiles)
    await callback.message.edit_text(
        "🎯 لطفاً حداکثر تعداد پیج‌های مختلف مجاز برای مشاهده استوری در یک روز را ارسال کنید (مثلاً: 3):",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="❌ انصراف", callback_data="admin_story_settings")
        ]])
    )


@router.message(SettingsState.waiting_for_max_story_profiles, F.text)
async def process_new_max_story_profiles(message: Message, state: FSMContext):
    if not message.text.isdigit() or int(message.text) <= 0:
        await message.answer("⚠️ لطفاً یک عدد صحیح مثبت ارسال کنید.")
        return
    val = int(message.text)
    settings.MAX_STORY_PROFILES_PER_DAY = val
    async with get_db_session() as session:
        await crud.set_system_setting(session, "max_story_profiles_per_day", val, "سقف مجاز پیج‌های مختلف در روز برای استوری")
        await crud.log_admin_action(session, message.from_user.id, "set_max_story_profiles", f"New value: {val}")
    await state.clear()
    await message.answer(f"✅ سقف پیج‌های مجاز روزانه برای مشاهده استوری به {val} پیج تغییر یافت.")


@router.callback_query(F.data == "set_story_monitor_quota")
async def cb_set_story_monitor_quota(callback: CallbackQuery, state: FSMContext):
    await state.set_state(SettingsState.waiting_for_story_monitor_quota)
    await callback.message.edit_text(
        "🔔 لطفاً میزان سهمیه کسر شده برای مانیتور کردن یک پیج را ارسال کنید (مثلاً: 5):",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="❌ انصراف", callback_data="admin_story_settings")
        ]])
    )


@router.message(SettingsState.waiting_for_story_monitor_quota, F.text)
async def process_new_story_monitor_quota(message: Message, state: FSMContext):
    if not message.text.isdigit() or int(message.text) <= 0:
        await message.answer("⚠️ لطفاً یک عدد صحیح مثبت ارسال کنید.")
        return
    val = int(message.text)
    settings.STORY_MONITOR_QUOTA_COST = val
    async with get_db_session() as session:
        await crud.set_system_setting(session, "story_monitor_quota_cost", val, "سهمیه فعال‌سازی مانیتورینگ پیج")
        await crud.log_admin_action(session, message.from_user.id, "set_story_monitor_quota", f"New value: {val}")
    await state.clear()
    await message.answer(f"✅ هزینه مانیتور کردن هر پیج با موفقیت به {val} سهمیه تغییر یافت.")


@router.callback_query(F.data == "set_max_monitored_profiles")
async def cb_set_max_monitored_profiles(callback: CallbackQuery, state: FSMContext):
    await state.set_state(SettingsState.waiting_for_max_monitored_profiles)
    await callback.message.edit_text(
        "📌 لطفاً سقف مجاز تعداد پیج‌های تحت مانیتور همزمان هر کاربر را ارسال کنید (مثلاً: 2):",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="❌ انصراف", callback_data="admin_story_settings")
        ]])
    )


@router.message(SettingsState.waiting_for_max_monitored_profiles, F.text)
async def process_new_max_monitored_profiles(message: Message, state: FSMContext):
    if not message.text.isdigit() or int(message.text) <= 0:
        await message.answer("⚠️ لطفاً یک عدد صحیح مثبت ارسال کنید.")
        return
    val = int(message.text)
    settings.MAX_MONITORED_PROFILES_PER_USER = val
    async with get_db_session() as session:
        await crud.set_system_setting(session, "max_monitored_profiles_per_user", val, "سقف پیج‌های مانیتور همزمان هر کاربر")
        await crud.log_admin_action(session, message.from_user.id, "set_max_monitored_profiles", f"New value: {val}")
    await state.clear()
    await message.answer(f"✅ سقف پیج‌های تحت مانیتور هر کاربر با موفقیت به {val} پیج تغییر یافت.")
