import logging
from datetime import datetime
from pathlib import Path

from aiogram import Router, F, Bot
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery, Message, InlineKeyboardMarkup, InlineKeyboardButton,
    FSInputFile
)

from bot.config import settings
from bot.downloader.account_pool import account_pool
from bot.services.backup import (
    create_backup_zip, restore_backup_zip, backup_service, BACKUP_DIR, ensure_backup_dir
)

logger = logging.getLogger(__name__)

router = Router()


class AdminBackupStates(StatesGroup):
    waiting_for_backup_file = State()


def is_admin(user_id: int) -> bool:
    return user_id in settings.admin_id_list


def get_backup_menu_keyboard() -> InlineKeyboardMarkup:
    auto_status = "🟢 فعال" if backup_service.is_enabled else "🔴 غیرفعال"
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="📥 دریافت فایل بکاپ هم‌اکنون (ZIP)", callback_data="download_backup_now"),
        ],
        [
            InlineKeyboardButton(text="📤 بازیابی ربات از فایل بکاپ (Restore)", callback_data="prompt_restore_backup"),
        ],
        [
            InlineKeyboardButton(text=f"🔄 بکاپ خودکار روزانه: {auto_status}", callback_data="toggle_auto_backup"),
        ],
        [
            InlineKeyboardButton(text="🔙 بازگشت به منوی ادمین", callback_data="admin_menu")
        ]
    ])


@router.callback_query(F.data == "admin_backup")
async def cb_admin_backup_menu(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ دسترسی غیرمجاز.", show_alert=True)
        return

    await state.clear()

    # Get database size
    db_file = settings.DATA_DIR / "bot.db"
    db_size_kb = (db_file.stat().st_size / 1024) if db_file.exists() else 0
    if db_size_kb >= 1024:
        db_size_str = f"{db_size_kb / 1024:.2f} مگابایت"
    else:
        db_size_str = f"{db_size_kb:.1f} کیلوبایت"

    last_time_str = (
        backup_service.last_backup_time.strftime("%Y-%m-%d %H:%M:%S")
        if backup_service.last_backup_time else "هنوز ثبت نشده (یا به تازگی ری‌استارت شده)"
    )

    text = (
        "📦 **سیستم پشتیبان‌گیری و بازیابی جامع ربات (Backup & Restore)**\n\n"
        f"💾 حجم پایگاه داده (bot.db): **{db_size_str}**\n"
        f"🍪 تعداد اکانت‌های کوکی: **{account_pool.total_count} اکانت**\n"
        f"⏰ آخرین بکاپ خودکار ارسال‌شده: `{last_time_str}`\n"
        f"⚙️ زمان‌بندی بکاپ خودکار: **هر ۲۴ ساعت به پی‌وی ادمین**\n\n"
        "💡 **توضیحات:**\n"
        "• **دریافت فایل:** یک فایل ZIP فشرده شامل کل دیتابیس (اطلاعات کاربران، آمار، سهمیه‌ها، کش، کانال‌ها) "
        "و تمام فایل‌های کوکی اکانت‌ها برای شما ارسال می‌شود.\n"
        "• **بازیابی:** در صورت تعویض سرور یا بروز هرگونه مشکل، با ارسال فایل ZIP قبلی، "
        "تمام اطلاعات و اکانت‌های ربات در چند ثانیه بازیابی می‌شوند."
    )

    await callback.message.edit_text(text, reply_markup=get_backup_menu_keyboard())


@router.callback_query(F.data == "download_backup_now")
async def cb_download_backup_now(callback: CallbackQuery, bot: Bot):
    if not is_admin(callback.from_user.id):
        return

    await callback.answer("⏳ در حال ساخت آرشیو فشرده بکاپ...", show_alert=False)
    progress_msg = await callback.message.answer("📦 در حال استخراج پایگاه داده و بسته‌بندی کوکی‌ها... لطفاً چند لحظه صبر کنید.")

    try:
        zip_path = create_backup_zip()
        size_mb = zip_path.stat().st_size / (1024 * 1024)
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        caption = (
            "✅ **نسخه پشتیبان دستی ربات دانلودچی**\n\n"
            f"📅 تاریخ ایجاد: `{now_str}`\n"
            f"💾 حجم فایل: `{size_mb:.2f} مگابایت`\n"
            f"🍪 کوکی‌های پشتیبان‌گیری شده: `{account_pool.total_count} اکانت`\n\n"
            "🛡️ این فایل را در مکانی امن نگه دارید. در صورت نیاز به بازیابی، می‌توانید همین فایل را به ربات بفرستید."
        )

        input_doc = FSInputFile(str(zip_path), filename=zip_path.name)
        await bot.send_document(
            chat_id=callback.from_user.id,
            document=input_doc,
            caption=caption
        )
        await progress_msg.delete()
    except Exception as e:
        logger.error(f"Failed to generate backup: {e}", exc_info=True)
        await progress_msg.edit_text(f"❌ خطا در ساخت فایل بکاپ: {e}")


@router.callback_query(F.data == "toggle_auto_backup")
async def cb_toggle_auto_backup(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return

    backup_service.is_enabled = not backup_service.is_enabled
    status_msg = "فعال شد 🟢" if backup_service.is_enabled else "غیرفعال شد 🔴"
    await callback.answer(f"بکاپ خودکار روزانه {status_msg}", show_alert=True)
    await cb_admin_backup_menu(callback, state)


@router.callback_query(F.data == "prompt_restore_backup")
async def cb_prompt_restore_backup(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return

    await state.set_state(AdminBackupStates.waiting_for_backup_file)

    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="❌ انصراف", callback_data="admin_backup")
    ]])

    text = (
        "📤 **بازیابی اطلاعات ربات از فایل پشتیبان (Restore)**\n\n"
        "لطفاً فایل بکاپ با پسوند `.zip` که قبلاً توسط ربات دانلود شده است را **به صورت فایل (Document)** در همین صفحه بفرستید.\n\n"
        "⚠️ **هشدار مهم:**\n"
        "با بازیابی این فایل، دیتابیس فعلی و کوکی‌های سرور با اطلاعات درون بکاپ جایگزین می‌شوند. "
        "(یک نسخه پشتیبان موقت از اطلاعات فعلی به عنوان Rollback قبل از اعمال ذخیره خواهد شد)."
    )

    await callback.message.edit_text(text, reply_markup=kb)


@router.message(AdminBackupStates.waiting_for_backup_file, F.document)
async def handle_backup_file_upload(message: Message, state: FSMContext, bot: Bot):
    if not is_admin(message.from_user.id):
        return

    doc = message.document
    if not doc.file_name or not doc.file_name.lower().endswith(".zip"):
        await message.reply("❌ فایل ارسال شده معتبر نیست. لطفاً حتماً یک فایل فشرده با پسوند `.zip` ارسال کنید.")
        return

    wait_msg = await message.reply("⏳ در حال دریافت فایل بکاپ و اعتبارسنجی...")

    try:
        ensure_backup_dir()
        temp_dest = BACKUP_DIR / f"upload_{doc.file_name}"
        await bot.download(doc, destination=temp_dest)

        await wait_msg.edit_text("🔄 فایل دریافت شد. در حال استخراج و بازیابی اطلاعات پایگاه داده و کوکی‌ها...")

        success, details = restore_backup_zip(temp_dest)

        # Cleanup uploaded temp zip
        try:
            temp_dest.unlink()
        except Exception:
            pass

        await state.clear()

        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🔙 بازگشت به مدیریت بکاپ", callback_data="admin_backup")
        ]])

        await wait_msg.edit_text(details, reply_markup=kb)

    except Exception as e:
        logger.error(f"Error handling backup file upload: {e}", exc_info=True)
        await wait_msg.edit_text(f"❌ خطا در پردازش فایل بکاپ: {e}")
