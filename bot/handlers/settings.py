import logging
from typing import Tuple, Dict, Any
from aiogram import Router, F, Bot
from aiogram.filters import Command
from aiogram.types import (
    Message, CallbackQuery,
    InlineKeyboardMarkup, InlineKeyboardButton
)

from bot.database.session import get_db_session
from bot.database import crud
from bot.utils.keyboards import ikb_btn
from bot.utils.telegram_helpers import safe_reply, safe_edit

logger = logging.getLogger(__name__)
router = Router(name="settings_router")


def render_settings_view(user_settings: Dict[str, Any]) -> Tuple[str, InlineKeyboardMarkup]:
    send_as_file = user_settings.get("send_as_file", False)
    include_caption = user_settings.get("include_caption", True)
    default_format = user_settings.get("default_format", "video")

    format_labels = {
        "video": "🎬 فقط ویدیو",
        "audio": "🎵 فقط صوت (MP3)",
        "both": "🎬+🎵 هر دو (ویدیو + صوت)"
    }
    format_text = format_labels.get(default_format, "🎬 فقط ویدیو")

    send_as_text = "📁 فایل داکیومنت (کیفیت ۱۰۰٪ اصلی بدون افت کیفیت تلگرام)" if send_as_file else "🎥 معمولی (پلیر ویدیو و عکس تلگرام)"
    caption_text = "✅ فعال (ارسال همراه با متن کپشن)" if include_caption else "❌ غیرفعال (فایل خام بدون کپشن)"

    msg = (
        "⚙️ **تنظیمات اختصاصی دانلود شما:**\n\n"
        "در این بخش می‌توانید نحوه دریافت فایل‌ها، کیفیت و فرمت پیش‌فرض را شخصی‌سازی کنید:\n\n"
        f"📁 **حالت ارسال رسانه‌ها:**\n└ {send_as_text}\n\n"
        f"📝 **ارسال متن کپشن همراه فایل:**\n└ {caption_text}\n\n"
        f"🎬 **فرمت پیش‌فرض دانلود ویدیوها:**\n└ {format_text}\n\n"
        "👇 *برای تغییر هر گزینه، روی دکمه مربوطه بزنید:*"
    )

    btn_file = "📁 حالت ارسال: فایل اصلی (بدون فشرده‌سازی)" if send_as_file else "🎥 حالت ارسال: مدیا معمولی"
    btn_cap = "📝 کپشن همراه فایل: ✅ فعال" if include_caption else "📝 کپشن همراه فایل: ❌ غیرفعال"
    btn_fmt = f"🎬 فرمت پیش‌فرض: {format_text}"

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [ikb_btn(text=btn_file, callback_data="toggle_setting:send_as_file", style="success" if send_as_file else "primary")],
        [ikb_btn(text=btn_cap, callback_data="toggle_setting:include_caption", style="success" if include_caption else None)],
        [ikb_btn(text=btn_fmt, callback_data="cycle_setting:default_format", style="primary")],
        [ikb_btn(text="🔄 بازنشانی به پیش‌فرض", callback_data="reset_user_settings", style="danger")],
        [ikb_btn(text="🔙 بازگشت به حساب", callback_data="acc_back")],
    ])
    return msg, kb


@router.message(Command("settings"))
@router.message(Command("setting"))
@router.message(F.text == "⚙️ تنظیمات")
async def show_settings_message(message: Message):
    user_id = message.from_user.id
    async with get_db_session() as session:
        user_settings = await crud.get_user_settings(session, user_id)

    text, kb = render_settings_view(user_settings)
    await safe_reply(message, text, reply_markup=kb)


@router.callback_query(F.data == "open_user_settings")
async def cb_open_user_settings(callback: CallbackQuery):
    user_id = callback.from_user.id
    async with get_db_session() as session:
        user_settings = await crud.get_user_settings(session, user_id)

    text, kb = render_settings_view(user_settings)
    try:
        await safe_edit(callback.message, text, reply_markup=kb)
    except Exception:
        await safe_reply(callback.message, text, reply_markup=kb)
    await callback.answer()


@router.callback_query(F.data.startswith("toggle_setting:"))
async def cb_toggle_setting(callback: CallbackQuery):
    setting_key = callback.data.split(":", 1)[1]
    user_id = callback.from_user.id

    async with get_db_session() as session:
        current = await crud.get_user_settings(session, user_id)
        if setting_key == "send_as_file":
            new_val = not current.get("send_as_file", False)
            updated = await crud.update_user_settings(session, user_id, send_as_file=new_val)
            status_text = "کیفیت اصلی (فایل داکیومنت) فعال شد." if new_val else "حالت معمولی فعال شد."
        elif setting_key == "include_caption":
            new_val = not current.get("include_caption", True)
            updated = await crud.update_user_settings(session, user_id, include_caption=new_val)
            status_text = "کپشن همراه فایل فعال شد." if new_val else "کپشن همراه فایل غیرفعال شد."
        else:
            updated = current
            status_text = "تنظیمات بروزرسانی شد."

    text, kb = render_settings_view(updated)
    await safe_edit(callback.message, text, reply_markup=kb)
    await callback.answer(f"✅ {status_text}")


@router.callback_query(F.data.startswith("cycle_setting:"))
async def cb_cycle_setting(callback: CallbackQuery):
    user_id = callback.from_user.id
    async with get_db_session() as session:
        current = await crud.get_user_settings(session, user_id)
        curr_fmt = current.get("default_format", "video")
        # Cycle: video -> audio -> both -> video
        cycle_map = {
            "video": "audio",
            "audio": "both",
            "both": "video"
        }
        next_fmt = cycle_map.get(curr_fmt, "video")
        updated = await crud.update_user_settings(session, user_id, default_format=next_fmt)

    fmt_names = {"video": "فقط ویدیو", "audio": "فقط صوت", "both": "ویدیو + صوت"}
    text, kb = render_settings_view(updated)
    await safe_edit(callback.message, text, reply_markup=kb)
    await callback.answer(f"✅ فرمت پیش‌فرض: {fmt_names.get(next_fmt, next_fmt)}")


@router.callback_query(F.data == "reset_user_settings")
async def cb_reset_settings(callback: CallbackQuery):
    user_id = callback.from_user.id
    async with get_db_session() as session:
        updated = await crud.update_user_settings(
            session,
            user_id,
            send_as_file=False,
            include_caption=True,
            default_format="video"
        )
    text, kb = render_settings_view(updated)
    await safe_edit(callback.message, text, reply_markup=kb)
    await callback.answer("✅ تنظیمات به حالت اولیه بازگردانی شد.")
