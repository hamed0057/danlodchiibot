from aiogram import Router, F
from aiogram.filters import Command
from aiogram.types import Message, InlineKeyboardMarkup, InlineKeyboardButton, CallbackQuery
from sqlalchemy import select, desc

from bot.database.session import get_db_session
from bot.database import crud
from bot.database.models import Download
from bot.utils.keyboards import ikb_btn
from bot.utils.telegram_helpers import safe_answer

router = Router(name="history_router")

CONTENT_ICONS = {
    "reel": "🎬 ریلز اینستاگرام",
    "post": "🖼 پست اینستاگرام",
    "carousel": "📦 آلبوم اینستاگرام",
    "profile": "👤 عکس پروفایل",
    "story": "📸 استوری",
    "highlight": "🌟 هایلایت",
    "spotify": "🎧 آهنگ اسپاتیفای",
    "music": "🎵 موزیک",
    "tiktok": "🎵 تیک‌تاک",
    "pinterest": "📌 پینترست",
    "soundcloud": "☁️ ساندکلود",
    "reddit": "👽 ردیت",
    "unknown": "🔗 محتوا"
}


@router.message(F.text.in_({"📚 تاریخچه", "📚 تاریخچه دانلود"}))
@router.message(Command("history"))
async def btn_download_history(message: Message):
    user_id = message.from_user.id
    async with get_db_session() as session:
        downloads = await crud.get_user_download_history(session, user_id, limit=8)
        if not downloads:
            await safe_answer(
                message,
                "📚 **تاریخچه دانلود شما خالی است.**\n\n"
                "هنوز فایلی توسط شما دانلود نشده است. برای شروع، کافیست لینک هر پلتفرم پشتیبانی‌شده را ارسال کنید!"
            )
            return

        lines = ["📚 **آخرین دانلودهای شما:**\n"]
        buttons = []

        for idx, dl in enumerate(downloads, 1):
            type_name = CONTENT_ICONS.get(dl.content_type, "🔗 محتوا")
            date_str = dl.created_at.strftime("%Y/%m/%d %H:%M") if dl.created_at else "-"
            status_icon = "✅ موفق" if dl.status == "COMPLETED" else "❌ ناموفق"

            lines.append(
                f"{idx}. {type_name}\n"
                f"   📅 {date_str} | {status_icon}"
            )

            if dl.status == "COMPLETED" and dl.shortcode:
                buttons.append([
                    ikb_btn(
                        text=f"📥 دانلود مجدد #{idx} ({type_name})",
                        callback_data=f"redl:{dl.shortcode}",
                        style="primary"
                    )
                ])

        kb = InlineKeyboardMarkup(inline_keyboard=buttons) if buttons else None
        await safe_answer(message, "\n".join(lines), reply_markup=kb)


@router.callback_query(F.data.startswith("redl:"))
async def cb_redownload(callback: CallbackQuery):
    """Re-delivers cached media on click, or seamlessly re-enqueues from DB history if cache expired."""
    shortcode = callback.data.split(":", 1)[1]
    user_id = callback.from_user.id
    cached = None
    fallback_dl_url = None
    fallback_dl_type = None

    async with get_db_session() as session:
        cached = await crud.get_cached_media(session, shortcode)
        if not cached:
            for prefix in (
                "reel:", "post:", "story:", "profile:", "highlight:",
                "spotify:", "music:", "tiktok:", "pinterest:", "soundcloud:", "reddit:"
            ):
                cached = await crud.get_cached_media(session, f"{prefix}{shortcode}")
                if cached:
                    break
        if not cached:
            cached = await crud.get_archived_media(session, shortcode)
        if not cached:
            for prefix in (
                "reel:", "post:", "profile:", "spotify:", "music:",
                "tiktok:", "pinterest:", "soundcloud:", "reddit:"
            ):
                cached = await crud.get_archived_media(session, f"{prefix}{shortcode}")
                if cached:
                    break
        stmt = (
            select(Download)
            .where(Download.user_id == user_id, Download.shortcode == shortcode)
            .order_by(desc(Download.id))
            .limit(1)
        )
        prev_dl = (await session.execute(stmt)).scalar_one_or_none()
        if prev_dl and prev_dl.url:
            fallback_dl_url = prev_dl.url
            fallback_dl_type = prev_dl.content_type

        target_plat = crud.content_type_to_platform(fallback_dl_type or (cached.content_type if cached else ""))
        if target_plat and not await crud.is_platform_enabled(session, target_plat):
            _, p_label = crud.PLATFORM_META.get(target_plat, ("🌐", target_plat))
            await callback.answer(f"⛔ دانلود از {p_label} موقتاً غیرفعال است.", show_alert=True)
            return

    if cached:
        from bot.queue.manager import queue_manager
        from bot.queue.job import DownloadJob

        job = DownloadJob.create(
            user_id=user_id,
            chat_id=callback.message.chat.id,
            url=fallback_dl_url or f"https://instagram.com/p/{shortcode}/",
            content_type=cached.content_type,
            shortcode=shortcode,
            download_db_id=prev_dl.id if prev_dl else 0
        )

        sent = await queue_manager._send_cached_media(job, cached)
        if sent:
            await callback.answer("✅ فایل فوراً از حافظه کش ارسال شد.")
            return

    if fallback_dl_url:
        from bot.handlers.download import enqueue_download_url
        await callback.answer("🔄 در حال دانلود مجدد فایل...")
        await enqueue_download_url(
            bot=callback.bot,
            user_id=user_id,
            chat_id=callback.message.chat.id,
            url=fallback_dl_url,
            content_type=fallback_dl_type or "post",
            shortcode=shortcode,
            is_group=(callback.message.chat.type in ["group", "supergroup"])
        )
        return

    await callback.answer("⚠️ این فایل دیگر در کش موجود نیست. لطفاً مجدداً لینک آن را ارسال کنید.", show_alert=True)
