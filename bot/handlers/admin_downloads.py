import csv
import html
import io
import logging
from datetime import datetime
from typing import Optional

from aiogram import Router, F, Bot
from aiogram.types import (
    CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton,
    BufferedInputFile
)

from bot.config import settings
from bot.database.session import get_db_session
from bot.database import crud
from bot.database.models import Download

logger = logging.getLogger(__name__)

router = Router(name="admin_downloads_router")


def is_admin(user_id: int) -> bool:
    return user_id in settings.admin_id_list


TYPE_LABELS = {
    "all": "🌐 همه",
    "reel": "🎬 ریلز",
    "post": "🖼 پست",
    "story": "📸 استوری",
    "profile": "👤 پروفایل",
    "audio": "🎵 صوت",
}

TYPE_MAP = {
    "reel": ("🎬", "ریلز"),
    "post": ("🖼", "پست"),
    "carousel": ("🖼", "آلبوم"),
    "story": ("📸", "استوری"),
    "profile": ("👤", "پروفایل"),
    "audio": ("🎵", "صوت"),
    "spotify": ("🎧", "اسپاتیفای"),
    "music": ("🎵", "موزیک"),
    "tiktok": ("🎵", "تیک‌تاک"),
    "pinterest": ("📌", "پینترست"),
    "soundcloud": ("☁️", "ساندکلود"),
    "reddit": ("👽", "ردیت"),
    "highlight": ("🌟", "هایلایت"),
}


def build_filter_keyboard(current_type: str, current_page: int, total_pages: int) -> InlineKeyboardMarkup:
    # Filter buttons row
    filter_row1 = [
        InlineKeyboardButton(
            text=f"{'🔘' if current_type == 'all' else '⚪'} همه",
            callback_data="admin_dl_filter:all:0"
        ),
        InlineKeyboardButton(
            text=f"{'🔘' if current_type == 'reel' else '🎬'} ریلز",
            callback_data="admin_dl_filter:reel:0"
        ),
        InlineKeyboardButton(
            text=f"{'🔘' if current_type == 'post' else '🖼'} پست",
            callback_data="admin_dl_filter:post:0"
        ),
    ]
    filter_row2 = [
        InlineKeyboardButton(
            text=f"{'🔘' if current_type == 'story' else '📸'} استوری",
            callback_data="admin_dl_filter:story:0"
        ),
        InlineKeyboardButton(
            text=f"{'🔘' if current_type == 'profile' else '👤'} پروفایل",
            callback_data="admin_dl_filter:profile:0"
        ),
        InlineKeyboardButton(
            text=f"{'🔘' if current_type == 'audio' else '🎵'} صوت",
            callback_data="admin_dl_filter:audio:0"
        ),
    ]

    # Pagination buttons
    nav_row = []
    if current_page > 0:
        nav_row.append(
            InlineKeyboardButton(text="◀️ صفحه قبل", callback_data=f"admin_dl_page:{current_type}:{current_page - 1}")
        )
    nav_row.append(
        InlineKeyboardButton(text=f"📄 {current_page + 1} از {max(1, total_pages)}", callback_data="noop")
    )
    if current_page < total_pages - 1:
        nav_row.append(
            InlineKeyboardButton(text="صفحه بعد ▶️", callback_data=f"admin_dl_page:{current_type}:{current_page + 1}")
        )

    bottom_row = [
        InlineKeyboardButton(text="📊 دانلود خروجی کامل (CSV)", callback_data="export_downloads_csv"),
        InlineKeyboardButton(text="🔙 منوی ادمین", callback_data="admin_menu")
    ]

    keyboard = [filter_row1, filter_row2]
    if total_pages > 1 or current_page > 0:
        keyboard.append(nav_row)
    keyboard.append(bottom_row)

    return InlineKeyboardMarkup(inline_keyboard=keyboard)


@router.callback_query(F.data == "admin_downloads")
async def cb_admin_downloads(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ دسترسی غیرمجاز.", show_alert=True)
        return

    await render_downloads_page(callback, content_type="all", page=0)


@router.callback_query(F.data.startswith("admin_dl_filter:"))
async def cb_admin_dl_filter(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return

    parts = callback.data.split(":")
    ctype = parts[1]
    page = int(parts[2]) if len(parts) > 2 else 0
    await render_downloads_page(callback, content_type=ctype, page=page)


@router.callback_query(F.data.startswith("admin_dl_page:"))
async def cb_admin_dl_page(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return

    parts = callback.data.split(":")
    ctype = parts[1]
    page = int(parts[2])
    await render_downloads_page(callback, content_type=ctype, page=page)


async def render_downloads_page(callback: CallbackQuery, content_type: str = "all", page: int = 0):
    limit = 5
    offset = page * limit

    async with get_db_session() as session:
        downloads, total_count = await crud.get_downloads_categorized(
            session, content_type=content_type, limit=limit, offset=offset
        )
        summary = await crud.get_downloads_summary(session)

    total_pages = max(1, (total_count + limit - 1) // limit)
    current_label = TYPE_LABELS.get(content_type, content_type)

    header = (
        "📂 <b>آرشیو دانلودهای کاربران</b>\n\n"
        f"📊 <b>آمار:</b> کل: <b>{summary['total']}</b> | 🎬 <b>{summary['reel']}</b> | 🖼 <b>{summary['post']}</b> | 📸 <b>{summary['story']}</b> | 👤 <b>{summary['profile']}</b> | 🎵 <b>{summary['audio']}</b>\n"
        f"🔍 <b>فیلتر:</b> {current_label} ({total_count} مورد)\n"
        "──────────────────────\n"
    )

    items_text = []
    direct_file_buttons = []

    if not downloads:
        items_text.append("⚠️ هیچ دانلودی در این دسته‌بندی ثبت نشده است.")
    else:
        today_str = datetime.utcnow().strftime("%Y-%m-%d")
        for dl in downloads:
            status_icon = "✅" if dl.status == "COMPLETED" else ("⏳" if dl.status == "QUEUED" else "❌")
            type_icon, type_name = TYPE_MAP.get(dl.content_type, ("📁", dl.content_type))

            size_badge = f" • 💾 {dl.file_size / (1024 * 1024):.1f} MB" if dl.file_size and dl.file_size > 0 else ""

            if dl.created_at:
                dl_date = dl.created_at.strftime("%Y-%m-%d")
                if dl_date == today_str:
                    time_str = f"امروز {dl.created_at.strftime('%H:%M')}"
                else:
                    time_str = dl.created_at.strftime("%m/%d %H:%M")
            else:
                time_str = "-"

            clean_url = html.escape(dl.url)
            link_html = f'<a href="{clean_url}">مشاهده در اینستاگرام ↗️</a>'

            card = (
                f"🔹 <b>#{dl.id}</b> {type_icon} <b>{type_name}</b> {status_icon}{size_badge}\n"
                f"├ 👤 کاربر: <code>{dl.user_id}</code> • ⏰ {time_str}\n"
                f"└ 🔗 {link_html}"
            )
            items_text.append(card)

            # If it has a cached file_id, offer direct sending button
            if dl.file_id:
                direct_file_buttons.append(
                    InlineKeyboardButton(
                        text=f"📥 فایل #{dl.id}",
                        callback_data=f"admin_dl_get:{dl.id}"
                    )
                )

    full_text = header + "\n\n".join(items_text)
    kb = build_filter_keyboard(current_type=content_type, current_page=page, total_pages=total_pages)

    # Insert direct file buttons before navigation if available (2 per row)
    if direct_file_buttons:
        grouped = [direct_file_buttons[i:i + 2] for i in range(0, len(direct_file_buttons), 2)]
        new_keyboard = list(kb.inline_keyboard)
        for g in reversed(grouped):
            new_keyboard.insert(-1, g)
        kb = InlineKeyboardMarkup(inline_keyboard=new_keyboard)

    await callback.message.edit_text(full_text, reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True)


@router.callback_query(F.data.startswith("admin_dl_get:"))
async def cb_admin_dl_get_file(callback: CallbackQuery, bot: Bot):
    if not is_admin(callback.from_user.id):
        return

    dl_id = int(callback.data.split(":")[1])

    async with get_db_session() as session:
        from sqlalchemy import select
        res = await session.execute(select(Download).where(Download.id == dl_id))
        dl = res.scalar_one_or_none()

    if not dl or not dl.file_id:
        await callback.answer("❌ فایل کش شده برای این مورد در تلگرام یافت نشد.", show_alert=True)
        return

    await callback.answer("📤 در حال ارسال فایل از حافظه تلگرام...")
    caption = (
        f"📂 **آرشیو دانلود #{dl.id}**\n"
        f"نوع: `{dl.content_type}`\n"
        f"کاربر دانلودکننده: `{dl.user_id}`\n"
        f"لینک منبع: `{dl.url}`"
    )

    try:
        ctype = dl.content_type.lower()
        if ctype in ("reel", "video"):
            await bot.send_video(chat_id=callback.from_user.id, video=dl.file_id, caption=caption)
        elif ctype in ("photo", "profile", "story_photo"):
            await bot.send_photo(chat_id=callback.from_user.id, photo=dl.file_id, caption=caption)
        elif ctype == "audio":
            await bot.send_audio(chat_id=callback.from_user.id, audio=dl.file_id, caption=caption)
        else:
            # General document fallback
            await bot.send_document(chat_id=callback.from_user.id, document=dl.file_id, caption=caption)
    except Exception as e:
        logger.error(f"Failed to send cached file #{dl.id} to admin: {e}")
        await callback.message.answer(f"❌ ارسال فایل با خطا مواجه شد: {e}")


@router.callback_query(F.data == "export_downloads_csv")
async def cb_export_downloads_csv(callback: CallbackQuery, bot: Bot):
    if not is_admin(callback.from_user.id):
        return

    await callback.answer("⏳ در حال آماده‌سازی فایل خروجی CSV...", show_alert=False)
    progress_msg = await callback.message.answer("📊 در حال استخراج و ایجاد گزارش اکسل/CSV از کل لینک‌ها و فایل‌های کاربران...")

    try:
        async with get_db_session() as session:
            downloads = await crud.get_all_downloads_for_export(session, limit=5000)

        # Build CSV in memory with UTF-8 BOM so Excel opens it cleanly with Persian characters
        output = io.StringIO()
        output.write('\ufeff')  # UTF-8 BOM for Excel Persian display
        writer = csv.writer(output)

        writer.writerow([
            "Download_ID", "User_ID", "Content_Type", "Status",
            "Shortcode", "URL", "File_Size_Bytes", "File_ID",
            "Created_At", "Completed_At", "Error_Message"
        ])

        for dl in downloads:
            writer.writerow([
                dl.id,
                dl.user_id,
                dl.content_type,
                dl.status,
                dl.shortcode or "",
                dl.url,
                dl.file_size or 0,
                dl.file_id or "",
                dl.created_at.strftime("%Y-%m-%d %H:%M:%S") if dl.created_at else "",
                dl.completed_at.strftime("%Y-%m-%d %H:%M:%S") if dl.completed_at else "",
                (dl.error_message or "").replace("\n", " ")
            ])

        csv_bytes = output.getvalue().encode('utf-8-sig')
        timestamp_str = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = f"downloads_archive_{timestamp_str}.csv"

        input_file = BufferedInputFile(csv_bytes, filename=filename)

        caption = (
            "📊 **گزارش جامع تمام دانلودهای کاربران (CSV)**\n\n"
            f"📅 تاریخ تهیه: `{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}`\n"
            f"📦 تعداد کل رکوردهای گزارش: **{len(downloads)} ردیف**\n\n"
            "💡 این فایل شامل شناسه کاربر، نوع محتوا، وضعیت، تمام لینک‌های دانلود اینستاگرام و شناسه‌های فایل تلگرام است. "
            "می‌توانید آن را با اکسل یا هر نرم‌افزار آماری باز کنید."
        )

        await bot.send_document(
            chat_id=callback.from_user.id,
            document=input_file,
            caption=caption
        )
        await progress_msg.delete()

    except Exception as e:
        logger.error(f"Error exporting downloads CSV: {e}", exc_info=True)
        await progress_msg.edit_text(f"❌ خطا در ایجاد خروجی CSV: {e}")
