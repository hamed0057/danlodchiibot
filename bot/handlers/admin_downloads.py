import csv
import html
import io
import logging
from datetime import datetime

from aiogram import Router, F, Bot
from aiogram.types import (
    CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton,
    BufferedInputFile
)

from bot.config import settings
from bot.database.session import get_db_session
from bot.database import crud
from bot.database.models import Download
from bot.utils.keyboards import ikb_btn

logger = logging.getLogger(__name__)

router = Router(name="admin_downloads_router")


def is_admin(user_id: int) -> bool:
    return user_id in settings.admin_id_list


TYPE_LABELS = {
    "all": "🌐 همه",
    "instagram": "📸 اینستاگرام",
    "tiktok": "🎵 تیک‌تاک",
    "spotify": "🎧 اسپاتیفای",
    "pinterest": "📌 پینترست",
    "soundcloud": "☁️ ساندکلود",
    "reddit": "👽 ردیت",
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


async def _render_platforms_panel(callback: CallbackQuery):
    async with get_db_session() as session:
        statuses = await crud.get_all_platform_statuses(session)
        pstats = await crud.get_platform_stats(session)

    total = pstats["total"]
    lines = [
        "🌐 <b>مدیریت و آمار تفکیک‌شده پلتفرم‌ها</b>\n",
        f"📦 کل دانلودهای ثبت‌شده: <b>{total}</b>\n",
    ]
    rows = []
    plat_keys = list(crud.PLATFORM_CONTENT_TYPES.keys())
    for plat in plat_keys:
        emoji, label = crud.PLATFORM_META[plat]
        enabled = statuses.get(plat, True)
        cnt = pstats["counts"].get(plat, 0)
        pct = pstats["percentages"].get(plat, 0.0)
        badge = "🟢 فعال" if enabled else "🔴 غیرفعال"
        lines.append(f"{emoji} <b>{label}:</b> {cnt} ({pct}%) — {badge}")
        rows.append([
            ikb_btn(
                text=f"{emoji} {label}: {'🟢 فعال' if enabled else '🔴 غیرفعال'} ({pct}%)",
                callback_data=f"admin_plat_toggle:{plat}",
                style="success" if enabled else "danger",
            )
        ])

    lines.append("\n💡 <i>با لمس هر پلتفرم، می‌توانید دانلود آن را فوراً خاموش یا روشن کنید.</i>")
    rows.append([
        ikb_btn(text="📂 آرشیو دانلودها", callback_data="admin_downloads", style="primary"),
        ikb_btn(text="🔙 منوی ادمین", callback_data="admin_menu"),
    ])

    await callback.message.edit_text(
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode="HTML",
    )


@router.callback_query(F.data == "admin_platforms")
async def cb_admin_platforms(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ دسترسی غیرمجاز.", show_alert=True)
        return
    await _render_platforms_panel(callback)
    await callback.answer()


@router.callback_query(F.data.startswith("admin_plat_toggle:"))
async def cb_admin_plat_toggle(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ دسترسی غیرمجاز.", show_alert=True)
        return
    plat = callback.data.split(":", 1)[1]
    if plat not in crud.PLATFORM_CONTENT_TYPES:
        await callback.answer("پلتفرم نامعتبر.", show_alert=True)
        return
    async with get_db_session() as session:
        curr = await crud.is_platform_enabled(session, plat)
        new_val = not curr
        await crud.set_platform_enabled(session, plat, new_val)
    _, label = crud.PLATFORM_META[plat]
    await callback.answer(f"{label} {'فعال ✅' if new_val else 'غیرفعال ⛔'} شد.", show_alert=True)
    await _render_platforms_panel(callback)


def build_filter_keyboard(current_type: str, current_page: int, total_pages: int) -> InlineKeyboardMarkup:
    def _fbtn(key: str, text: str) -> InlineKeyboardButton:
        is_sel = (current_type == key)
        return ikb_btn(
            text=f"✓ {text}" if is_sel else text,
            callback_data=f"admin_dl_filter:{key}:0",
            style="primary" if is_sel else None,
        )

    filter_row1 = [_fbtn("all", "همه"), _fbtn("instagram", "اینستاگرام"), _fbtn("tiktok", "تیک‌تاک")]
    filter_row2 = [_fbtn("spotify", "اسپاتیفای"), _fbtn("pinterest", "پینترست"), _fbtn("soundcloud", "ساندکلود")]
    filter_row3 = [_fbtn("reddit", "ردیت"), _fbtn("story", "استوری"), _fbtn("profile", "پروفایل")]

    nav_row = []
    if current_page > 0:
        nav_row.append(
            ikb_btn(text="◀️ صفحه قبل", callback_data=f"admin_dl_page:{current_type}:{current_page - 1}")
        )
    nav_row.append(
        ikb_btn(text=f"📄 {current_page + 1} از {max(1, total_pages)}", callback_data="noop")
    )
    if current_page < total_pages - 1:
        nav_row.append(
            ikb_btn(text="صفحه بعد ▶️", callback_data=f"admin_dl_page:{current_type}:{current_page + 1}")
        )

    manage_row = [
        ikb_btn(text="🌐 مدیریت پلتفرم‌ها", callback_data="admin_platforms", style="success"),
        ikb_btn(text="📊 خروجی CSV", callback_data="export_downloads_csv"),
    ]
    bottom_row = [
        ikb_btn(text="🔙 منوی ادمین", callback_data="admin_menu")
    ]

    keyboard = [filter_row1, filter_row2, filter_row3]
    if total_pages > 1 or current_page > 0:
        keyboard.append(nav_row)
    keyboard.append(manage_row)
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
        pstats = await crud.get_platform_stats(session)

    total_pages = max(1, (total_count + limit - 1) // limit)
    current_label = TYPE_LABELS.get(content_type, content_type)

    c = pstats["counts"]
    p = pstats["percentages"]
    header = (
        "📂 <b>آرشیو و آمار تفکیک‌شده دانلودها</b>\n\n"
        f"📦 کل: <b>{pstats['total']}</b>\n"
        f"📸 اینستا: <b>{c['instagram']}</b> ({p['instagram']}%) • 🎵 تیک‌تاک: <b>{c['tiktok']}</b> ({p['tiktok']}%)\n"
        f"🎧 اسپاتیفای: <b>{c['spotify']}</b> ({p['spotify']}%) • ☁️ ساندکلود: <b>{c['soundcloud']}</b> ({p['soundcloud']}%)\n"
        f"📌 پینترست: <b>{c['pinterest']}</b> ({p['pinterest']}%) • 👽 ردیت: <b>{c['reddit']}</b> ({p['reddit']}%)\n\n"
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
            plat = crud.content_type_to_platform(dl.content_type)
            plat_label = crud.PLATFORM_META[plat][1] if plat in crud.PLATFORM_META else "منبع"
            link_html = f'<a href="{clean_url}">مشاهده در {plat_label} ↗️</a>'

            card = (
                f"🔹 <b>#{dl.id}</b> {type_icon} <b>{type_name}</b> {status_icon}{size_badge}\n"
                f"├ 👤 کاربر: <code>{dl.user_id}</code> • ⏰ {time_str}\n"
                f"└ 🔗 {link_html}"
            )
            items_text.append(card)

            if dl.file_id:
                direct_file_buttons.append(
                    ikb_btn(
                        text=f"📥 فایل #{dl.id}",
                        callback_data=f"admin_dl_get:{dl.id}"
                    )
                )

    full_text = header + "\n\n".join(items_text)
    kb = build_filter_keyboard(current_type=content_type, current_page=page, total_pages=total_pages)

    if direct_file_buttons:
        grouped = [direct_file_buttons[i:i + 2] for i in range(0, len(direct_file_buttons), 2)]
        new_keyboard = list(kb.inline_keyboard)
        for g in reversed(grouped):
            new_keyboard.insert(-2, g)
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
        if ctype in ("reel", "video", "tiktok", "reddit"):
            await bot.send_video(chat_id=callback.from_user.id, video=dl.file_id, caption=caption)
        elif ctype in ("photo", "profile", "story_photo", "pinterest"):
            await bot.send_photo(chat_id=callback.from_user.id, photo=dl.file_id, caption=caption)
        elif ctype in ("audio", "spotify", "soundcloud", "music"):
            await bot.send_audio(chat_id=callback.from_user.id, audio=dl.file_id, caption=caption)
        else:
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

        output = io.StringIO()
        output.write('\ufeff')
        writer = csv.writer(output)

        writer.writerow([
            "Download_ID", "User_ID", "Platform", "Content_Type", "Status",
            "Shortcode", "URL", "File_Size_Bytes", "File_ID",
            "Created_At", "Completed_At", "Error_Message"
        ])

        for dl in downloads:
            writer.writerow([
                dl.id,
                dl.user_id,
                crud.content_type_to_platform(dl.content_type) or "other",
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
            "💡 شامل پلتفرم، شناسه کاربر، نوع محتوا، وضعیت، لینک و شناسه فایل تلگرام."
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
