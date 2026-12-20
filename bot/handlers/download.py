import asyncio
import html
import json
import logging
import re
import time
from typing import Dict, Any, Optional
from aiogram import Router, F, Bot
from aiogram.types import (
    Message, CallbackQuery,
    InlineKeyboardMarkup, InlineKeyboardButton
)
from aiogram.fsm.context import FSMContext
from aiogram.exceptions import TelegramBadRequest, TelegramAPIError
from bot.config import settings
from bot.database.session import get_db_session
from bot.database import crud
from bot.downloader.extractor import extract_instagram_url, parse_instagram_url, extract_supported_url, parse_supported_url
from bot.downloader.account_pool import account_pool
from bot.downloader.instagram import downloader, NO_ACCOUNT_STORIES_MSG
from bot.downloader.spotify import spotify_downloader
from bot.queue.manager import queue_manager
from bot.queue.job import DownloadJob
from bot.utils.messages import get_quota_exceeded_message
from bot.utils.keyboards import get_force_join_keyboard, get_quota_exceeded_keyboard, ikb_btn
from bot.middlewares.force_join import get_unjoined_channels, get_clean_join_message
from bot.utils.telegram_helpers import safe_answer, safe_reply, safe_edit, safe_send, safe_md, brand_title, brand_filename

logger = logging.getLogger(__name__)
router = Router(name="download_router")


def safe_markdown(text: Optional[str]) -> str:
    """Safely escapes Telegram Markdown v1 special characters in dynamic strings like usernames.
    Alias kept for backwards compatibility - prefer safe_md() from telegram_helpers."""
    return safe_md(text)



def extract_story_username(shortcode: Optional[str]) -> Optional[str]:
    """Safely extracts username from story identifier (which may be username or username_storyid)."""
    if not shortcode:
        return None
    m = re.match(r'^(.+)_(\d{6,})$', shortcode)
    return m.group(1) if m else shortcode


@router.message(F.text == "🌟 دانلود هایلایت‌ها")
async def handle_highlights_menu(message: Message, state: FSMContext):
    if not account_pool.has_connected_account():
        await state.clear()
        await safe_reply(
            message,
            f"⚠️ **بخش هایلایت‌ها موقتاً غیرفعال است**\n\n{NO_ACCOUNT_STORIES_MSG}"
        )
        return
    await state.set_state("waiting_for_highlight")
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        ikb_btn(text="❌ انصراف", callback_data="cancel_flow", style="danger")
    ]])
    await safe_reply(
        message,
        "🌟 **دانلود هایلایت‌های اینستاگرام**\n\n"
        "کافیست **لینک هایلایت** یا **نام کاربری پیج** مورد نظر را بفرستید:\n\n"
        "نمونه لینک:\n"
        "• `https://www.instagram.com/s/aGlnaGxpZ2h0...`\n\n"
        "نمونه آیدی:\n"
        "• `@username` یا `username`\n\n"
        "💡 *ربات تمام هایلایت‌های فعال پیج را با نام و تعداد برای شما نمایش داده و می‌توانید هرکدام را خواستید دانلود کنید.*",
        reply_markup=kb
    )


@router.callback_query(F.data == "cancel_flow")
async def cb_cancel_flow(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.answer("عملیات لغو شد.")
    try:
        await safe_edit(callback.message, "✅ عملیات لغو شد. هر زمان خواستید لینک یا آیدی اینستاگرام ارسال کنید.")
    except Exception:
        pass


@router.message(F.text)
async def handle_instagram_link(message: Message, bot: Bot, state: FSMContext = None):
    text = message.text.strip()
    curr_state = await state.get_state() if state else None
    is_group = (message.chat.type in ["group", "supergroup"])

    url = extract_supported_url(text)
    if not url:
        # In private chat, give a helpful hint for unrecognized messages instead of silent ignore
        if not is_group and not text.startswith('/'):
            if curr_state in ("waiting_for_highlight", "UserDownloadFlow:waiting_for_story"):
                kb = InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text="❌ انصراف", callback_data="cancel_flow")
                ]])
                await safe_reply(
                    message,
                    "⚠️ لینک یا آیدی وارد شده معتبر نیست.\n"
                    "لطفاً آیدی پیج (مثل `@username`) یا لینک صحیح اینستاگرام ارسال کنید:",
                    reply_markup=kb
                )
            elif not curr_state:
                hint_kb = InlineKeyboardMarkup(inline_keyboard=[
                    [
                        ikb_btn("🌐 نمونه لینک‌ها", callback_data="show_platforms", style="primary"),
                        ikb_btn("🔎 جستجوی آهنگ", switch_inline_query_current_chat="", style="success"),
                    ]
                ])
                await safe_reply(
                    message,
                    "🔗 **لینک پشتیبانی‌شده شناسایی نشد!**\n\n"
                    "کافیست لینک یکی از پلتفرم‌های زیر را مستقیم بفرستید تا هوشمند دانلود شود:\n"
                    "• 📸 **اینستاگرام** (ریلز، پست، آلبوم، پروفایل، استوری/هایلایت)\n"
                    "• 🎵 **تیک‌تاک** (ویدیو بدون واترمارک و اسلاید عکس)\n"
                    "• 🎧 **اسپاتیفای** و ☁️ **ساندکلود** (آهنگ MP3 با کاور اصلی)\n"
                    "• 📌 **پینترست** (عکس کیفیت اصلی و ویدیو)\n"
                    "• 👽 **ردیت** (ویدیو با صدا، عکس و گالری)\n\n"
                    "💡 برای پروفایل اینستاگرام می‌توانید فقط آیدی (مثل `natgeo`) بفرستید.",
                    reply_markup=hint_kb
                )
        return

    user_id = message.from_user.id
    chat_id = message.chat.id

    # 1. Force Join Check ONLY when user sends a download link (private chat)
    if not is_group:
        unjoined = await get_unjoined_channels(bot, user_id)
        if unjoined:
            if state:
                await state.update_data(pending_download_url=url)
            kb = get_force_join_keyboard(unjoined)
            await safe_reply(message, get_clean_join_message(), reply_markup=kb)
            return

    content_type, shortcode = parse_supported_url(url)

    # Resolve modern Instagram /share/... links cleanly before routing/quota check
    if content_type == 'share':
        resolved_url = await downloader.resolve_share_url(url)
        if resolved_url and resolved_url != url:
            url = resolved_url
            content_type, shortcode = parse_supported_url(url)

    # Resolve short Spotify share links (spotify.link/...)
    if content_type == 'spotify_short':
        resolved_url = await spotify_downloader.resolve_short_url(url)
        if resolved_url and resolved_url != url:
            url = resolved_url
            content_type, shortcode = parse_supported_url(url)

    # Inform clearly if user sent a Spotify or SoundCloud playlist/album instead of single track (without consuming quota)
    if content_type == 'spotify_collection':
        await safe_reply(
            message,
            "🎧 **دانلود از اسپاتیفای**\n\n"
            "در حال حاضر دانلود **تک‌آهنگ** اسپاتیفای پشتیبانی می‌شود.\n"
            "💡 لطفاً لینک مستقیم خود آهنگ (`open.spotify.com/track/...`) را ارسال کنید."
        )
        return

    if content_type == 'soundcloud_collection':
        await safe_reply(
            message,
            "☁️ **دانلود از ساندکلود**\n\n"
            "در حال حاضر دانلود **تک‌آهنگ** ساندکلود پشتیبانی می‌شود.\n"
            "💡 لطفاً لینک مستقیم خود آهنگ را ارسال کنید."
        )
        return

    # Only coerce to 'story' when user sent a profile username/story link, NOT a TikTok/Spotify/Reddit link!
    if curr_state and "waiting_for_story" in str(curr_state) and shortcode and content_type in ('profile', 'story', 'unknown'):
        content_type = 'story'
        url = f"https://www.instagram.com/stories/{shortcode}/"

    # If in waiting_for_highlight state and user sent a profile username
    if curr_state and "waiting_for_highlight" in str(curr_state):
        if content_type == 'profile' and shortcode:
            if not account_pool.has_connected_account():
                await safe_reply(message, f"⚠️ **بخش هایلایت‌ها موقتاً غیرفعال است**\n\n{NO_ACCOUNT_STORIES_MSG}")
                if state:
                    await state.clear()
                return
            clean_name = shortcode.strip().lstrip('@')
            safe_name = safe_markdown(clean_name)
            wait_msg = await message.reply(f"⏳ در حال جستجوی هایلایت‌های پیج @{clean_name}...")
            highlights = await downloader.get_user_highlights(clean_name)
            if not highlights:
                await wait_msg.edit_text(f"❌ هیچ هایلایتی برای پیج @{clean_name} یافت نشد یا پیج خصوصی است.")
                if state:
                    await state.clear()
                return
            rows = []
            for h in highlights[:15]:
                h_title = h['title'] or "هایلایت"
                h_cnt = h.get('media_count', 0)
                btn_label = f"🌟 {h_title} ({h_cnt} استوری)" if h_cnt else f"🌟 {h_title}"
                rows.append([
                    InlineKeyboardButton(
                        text=btn_label,
                        callback_data=f"dl_hl:{h['id']}"
                    )
                ])
            await safe_edit(
                wait_msg,
                f"🌟 **هایلایت‌های پیج @{safe_name}:**\n\n"
                f"تعداد هایلایت‌ها: {len(highlights)} عدد\n"
                "برای دانلود، هایلایت مورد نظر را انتخاب کنید:",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=rows)
            )
            if state:
                await state.clear()
            return

    await enqueue_download_url(
        bot=bot,
        user_id=user_id,
        chat_id=chat_id,
        url=url,
        content_type=content_type,
        shortcode=shortcode,
        is_group=is_group,
        reply_to_message_id=message.message_id
    )
    if state:
        await state.clear()


async def enqueue_download_url(
    bot: Bot,
    user_id: int,
    chat_id: int,
    url: str,
    content_type: str,
    shortcode: Optional[str] = None,
    is_group: bool = False,
    reply_to_message_id: Optional[int] = None
) -> bool:
    """Consumes quota, creates download record, and enqueues the job cleanly."""
    if is_group and not settings.ALLOW_GROUP_DOWNLOADS:
        return False

    # Check per-group auto-download / clean-mode settings & per-platform admin toggle BEFORE quota!
    grp_clean_mode = False
    grp_show_buttons = True
    async with get_db_session() as pre_session:
        if is_group:
            try:
                chat_obj = await bot.get_chat(chat_id)
                chat_title = getattr(chat_obj, "title", None)
            except Exception:
                chat_title = None
            await crud.get_or_create_group(pre_session, chat_id, title=chat_title)
            gs = await crud.get_group_settings(pre_session, chat_id)
            if not gs["is_active"]:
                # Group admin disabled auto-download in this group; stay quiet!
                return False
            grp_clean_mode = gs["clean_mode"]
            grp_show_buttons = gs["show_buttons"]

        plat_key = crud.content_type_to_platform(content_type)
        if plat_key and not await crud.is_platform_enabled(pre_session, plat_key):
            if not (is_group and grp_clean_mode):
                p_emoji, p_label = crud.PLATFORM_META.get(plat_key, ("🌐", plat_key))
                await safe_send(
                    bot,
                    chat_id=chat_id,
                    text=f"⚠️ دانلود از {p_emoji} **{p_label}** موقتاً توسط مدیر ربات غیرفعال شده است.\n\n💰 سهمیه‌ای از شما کسر نشد.",
                    reply_to_message_id=reply_to_message_id,
                )
            return False

    # Stories & Highlights require a connected Instagram cookie account.
    # Check BEFORE consuming quota or queueing!
    if content_type in ('story', 'highlight') and not account_pool.has_connected_account():
        await safe_send(
            bot,
            chat_id=chat_id,
            text=f"⚠️ **این بخش موقتاً در دسترس نیست**\n\n{NO_ACCOUNT_STORIES_MSG}",
            reply_to_message_id=reply_to_message_id
        )
        return False

    if queue_manager.is_user_processing_url(user_id, url):
        await safe_send(
            bot,
            chat_id=chat_id,
            text=(
                "⚠️ **این درخواست قبلاً توسط شما ارسال شده و در صف دانلود است!**\n\n"
                "ربات در حال آماده‌سازی و دانلود فایل شماست.\n"
                "لطفاً صبور باشید و تا ارسال فایل، درخواست تکراری ارسال نکنید."
            ),
            reply_to_message_id=reply_to_message_id,
        )
        return False

    # Prevent a single user from overwhelming the queue
    user_active_jobs = queue_manager.get_user_active_jobs_count(user_id)
    if user_active_jobs >= 3:
        await safe_send(
            bot,
            chat_id=chat_id,
            text=(
                "⚠️ **تعداد درخواست‌های همزمان شما به سقف مجاز (۳ دانلود) رسیده است!**\n\n"
                "ربات در حال حاضر مشغول آماده‌سازی فایل‌های قبلی شماست.\n"
                "لطفاً صبور باشید تا دانلود‌های قبلی تمام شوند، سپس لینک جدید ارسال کنید."
            ),
            reply_to_message_id=reply_to_message_id,
        )
        return False

    async with get_db_session() as session:
        dyn = await crud.get_dynamic_story_settings(session)
        free_repeat_setting = await crud.get_system_setting(
            session,
            "free_repeat_downloads_same_day",
            settings.FREE_REPEAT_DOWNLOADS_SAME_DAY
        )
        is_free_repeat_enabled = str(free_repeat_setting).lower() in ("true", "1", "yes")

        # Check if THIS specific user has already downloaded this media today
        is_downloaded_today = False
        if is_free_repeat_enabled:
            is_downloaded_today = await crud.has_user_downloaded_today(
                session=session,
                user_id=user_id,
                url=url,
                shortcode=shortcode
            )

        # If story, verify daily profile limit
        is_already_viewed_story = False
        if content_type == 'story' and shortcode:
            target = extract_story_username(shortcode) or shortcode
            can_view, v_count, is_already_viewed_story = await crud.check_can_view_story_profile(
                session=session,
                user_id=user_id,
                target_username=target,
                max_allowed=dyn["max_story_profiles_per_day"]
            )
            if not can_view:
                limit_msg = (
                    "⚠️ **محدودیت مشاهده استوری روزانه!**\n\n"
                    f"شما امروز استوری‌های **{v_count} پیج مختلف** را مشاهده کرده‌اید که سقف مجاز روزانه ({dyn['max_story_profiles_per_day']} پیج در روز) است.\n\n"
                    "⏳ برای جلوگیری از بلاک شدن توسط اینستاگرام، این محدودیت در ساعت ۰۰:۰۰ بامداد ریست خواهد شد."
                )
                await safe_send(bot, chat_id=chat_id, text=limit_msg, reply_to_message_id=reply_to_message_id)
                return False

        # Determine quota needed for this request
        if is_downloaded_today:
            quota_needed = 0
            logger.info(f"User {user_id} repeat-downloading {shortcode or url} today: 0 quota consumed.")
        elif content_type == 'story':
            quota_needed = 0 if (is_already_viewed_story and is_free_repeat_enabled) else dyn["story_quota_cost"]
        else:
            quota_needed = 1

        # Check & consume quota only if quota_needed > 0
        if quota_needed > 0:
            has_quota = await crud.consume_download_quota(
                session=session,
                telegram_id=user_id,
                amount=quota_needed,
                default_daily=settings.DEFAULT_DAILY_QUOTA
            )

            if not has_quota:
                quota_msg = get_quota_exceeded_message(
                    bot_username=settings.BOT_USERNAME,
                    user_id=user_id,
                    reward_amount=settings.DEFAULT_REFERRAL_REWARD
                )
                if quota_needed > 1:
                    quota_msg = (
                        f"⚠️ **سهمیه دانلود کافی نیست!**\n\n"
                        f"مشاهده و دانلود استوری‌ها به **{quota_needed} سهمیه دانلود** نیاز دارد.\n\n" + quota_msg
                    )
                quota_kb = get_quota_exceeded_keyboard(settings.BOT_USERNAME, user_id)
                await bot.send_message(
                    chat_id=chat_id,
                    text=quota_msg,
                    reply_markup=quota_kb,
                    reply_to_message_id=reply_to_message_id,
                    parse_mode="Markdown"
                )
                return False

        # Record story profile view if applicable
        if content_type == 'story' and shortcode:
            target = extract_story_username(shortcode) or shortcode
            today_str = crud.get_utc_now().strftime("%Y-%m-%d")
            await crud.record_story_profile_view(session, user_id, target, today_str)

        # Create Download record in database (prepopulate caption from cache if available)
        cached_caption = None
        if shortcode:
            for ck in [f"{content_type}:{shortcode}", f"reel:{shortcode}", f"post:{shortcode}"]:
                c_item = await crud.get_cached_media(session, ck)
                if c_item and c_item.caption:
                    cached_caption = c_item.caption
                    break

        dl_record = await crud.create_download_record(
            session=session,
            user_id=user_id,
            chat_id=chat_id,
            url=url,
            shortcode=shortcode,
            content_type=content_type,
            caption=cached_caption
        )
        dl_record_id = dl_record.id

        # Fetch user settings for defaults
        user_settings = await crud.get_user_settings(session, user_id)

    label_map = {
        'profile': '👤 عکس پروفایل اینستاگرام',
        'story': '📸 استوری‌های فعال اینستاگرام',
        'highlight': '🌟 هایلایت اینستاگرام',
        'reel': '🎬 ریلز اینستاگرام',
        'post': '🖼 پست اینستاگرام',
        'tv': '🎬 ویدیو اینستاگرام',
        'share': '📸 محتوای اینستاگرام',
        'spotify': '🎧 آهنگ اسپاتیفای',
        'music': '🎵 موزیک درخواستی',
        'tiktok': '🎵 ویدیو تیک‌تاک (بدون واترمارک)',
        'pinterest': '📌 محتوای پینترست',
        'soundcloud': '☁️ آهنگ ساندکلود',
        'reddit': '👽 پست ردیت',
    }
    label = label_map.get(content_type, 'محتوا')
    if content_type in ('profile', 'story') and shortcode:
        target_name = f"@{safe_markdown(extract_story_username(shortcode) or shortcode)}"
    else:
        target_name = label
    
    is_worker_free = queue_manager.is_worker_available()
    queued_ahead = queue_manager.get_queued_count()
    downloading_count = queue_manager.get_active_downloading_count()
    total_ahead = queued_ahead + downloading_count
    queue_pos = total_ahead + 1

    free_badge = ""
    if quota_needed == 0 and (is_downloaded_today or is_already_viewed_story):
        free_badge = "\n🎁 **دانلود مجدد امروز: رایگان (بدون کسر سهمیه)**\n"

    if not is_worker_free or total_ahead > 0:
        status_text = (
            f"📥 **درخواست شما در صف دانلود قرار گرفت**\n{free_badge}\n"
            f"🎯 مورد درخواستی: **{label}** ({target_name})\n"
            f"👥 نوبت شما در صف: **نفر {queue_pos}**\n\n"
            f"⏳ به محض رسیدن نوبت، فایل خودکار برایتان ارسال می‌شود."
        )
    else:
        header_line = (
            f"🔍 **در حال دریافت {label} {target_name}...**"
            if content_type in ('profile', 'story')
            else f"⚡️ **در حال دریافت {label}...**"
        )
        status_text = (
            f"{header_line}{free_badge}\n\n"
            f"⏳ لطفاً چند لحظه منتظر بمانید، فایل با بهترین کیفیت ارسال می‌شود."
        )

    status_msg = None
    if not (is_group and grp_clean_mode):
        status_msg = await safe_send(
            bot,
            chat_id=chat_id,
            text=status_text,
            reply_to_message_id=reply_to_message_id
        )

    job = DownloadJob.create(
        user_id=user_id,
        chat_id=chat_id,
        url=url,
        content_type=content_type,
        shortcode=shortcode,
        download_db_id=dl_record_id,
        is_group=is_group,
        media_format=user_settings.get('default_format', 'video'),
        quota_cost=quota_needed,
        send_as_file=user_settings.get('send_as_file', False),
        include_caption=user_settings.get('include_caption', True),
        clean_mode=(is_group and grp_clean_mode),
        show_buttons=(grp_show_buttons if is_group else True)
    )
    job.status_message_id = status_msg.message_id if status_msg else None
    await queue_manager.enqueue_job(job)
    return True








@router.callback_query(F.data.startswith("get_stories:"))
async def cb_get_stories(callback: CallbackQuery, bot: Bot):
    """Triggered when user clicks 'مشاهده و دانلود استوری‌ها' on a profile picture."""
    if not account_pool.has_connected_account():
        await callback.answer(
            "⚠️ بخش استوری موقتاً غیرفعال است (اکانت متصل ندارد). دانلود پست، ریلز و پروفایل فعال است!",
            show_alert=True
        )
        return

    username = callback.data.split(":", 1)[1].strip().lstrip('@')
    user_id = callback.from_user.id
    chat_id = callback.message.chat.id
    is_group = (callback.message.chat.type in ["group", "supergroup"])

    if not is_group:
        unjoined = await get_unjoined_channels(bot, user_id)
        if unjoined:
            kb = get_force_join_keyboard(unjoined)
            await callback.message.reply(get_clean_join_message(), reply_markup=kb, parse_mode="Markdown")
            await callback.answer("⚠️ لطفاً ابتدا در کانال عضو شوید.", show_alert=True)
            return

    story_url = f"https://www.instagram.com/stories/{username}/"

    if queue_manager.is_user_processing_url(user_id, story_url):
        await callback.answer("⚠️ استوری‌های این کاربر قبلاً توسط شما ارسال شده و در حال پردازش در صف هستند.", show_alert=True)
        return

    async with get_db_session() as session:
        dyn = await crud.get_dynamic_story_settings(session)
        quota_needed = dyn["story_quota_cost"]
        max_profiles = dyn["max_story_profiles_per_day"]

        can_view, v_count, is_already_viewed = await crud.check_can_view_story_profile(
            session=session,
            user_id=user_id,
            target_username=username,
            max_allowed=max_profiles
        )
        if not can_view:
            await callback.answer(
                f"⚠️ شما امروز به سقف مشاهده استوری ({max_profiles} پیج مختلف) رسیده‌اید. فردا دوباره تلاش کنید.",
                show_alert=True
            )
            return

        free_repeat_setting = await crud.get_system_setting(
            session, "free_repeat_downloads_same_day", settings.FREE_REPEAT_DOWNLOADS_SAME_DAY
        )
        is_free_repeat_enabled = str(free_repeat_setting).lower() in ("true", "1", "yes")

        if is_already_viewed and is_free_repeat_enabled:
            quota_needed = 0

        if quota_needed > 0:
            has_quota = await crud.consume_download_quota(
                session=session,
                telegram_id=user_id,
                amount=quota_needed,
                default_daily=settings.DEFAULT_DAILY_QUOTA
            )
            if not has_quota:
                quota_msg = get_quota_exceeded_message(
                    bot_username=settings.BOT_USERNAME,
                    user_id=user_id,
                    reward_amount=settings.DEFAULT_REFERRAL_REWARD
                )
                quota_kb = get_quota_exceeded_keyboard(settings.BOT_USERNAME, user_id)
                await callback.message.reply(
                    quota_msg,
                    reply_markup=quota_kb,
                    parse_mode="Markdown"
                )
                await callback.answer("⚠️ سهمیه دانلود شما به پایان رسیده است!", show_alert=True)
                return

        today_str = crud.get_utc_now().strftime("%Y-%m-%d")
        await crud.record_story_profile_view(session, user_id, username, today_str)

        dl_record = await crud.create_download_record(
            session=session,
            user_id=user_id,
            chat_id=chat_id,
            url=story_url,
            shortcode=username,
            content_type='story'
        )
        dl_record_id = dl_record.id

    await callback.answer("⏳ در حال ثبت در صف دانلود...")
    is_worker_free = queue_manager.is_worker_available()
    queued_ahead = queue_manager.get_queued_count()
    downloading_count = queue_manager.get_active_downloading_count()
    total_ahead = queued_ahead + downloading_count
    queue_pos = total_ahead + 1

    safe_user = safe_markdown(username)
    if not is_worker_free or total_ahead > 0:
        status_text = (
            f"📥 **در صف دانلود قرار گرفتید!**\n\n"
            f"📸 استوری‌های فعال: **@{safe_user}**\n"
            f"👥 موقعیت شما: **نفر {queue_pos} در صف انتظار**\n"
            f"⏱ وضعیت: **در نوبت استخراج و پردازش**\n\n"
            f"⚠️ **توجه:** لطفاً تا اتمام دانلود و ارسال استوری‌ها صبور باشید و دستور یا دکمه دیگری نزنید."
        )
    else:
        status_text = (
            f"📸 دریافت استوری‌های فعال @{safe_user}\n"
            f"⚡️ **نوبت شماست!**\n\n"
            f"⏳ در حال استخراج و دانلود استوری‌ها با بالاترین کیفیت...\n"
            f"⚠️ لطفاً چند لحظه تا ارسال صبور باشید."
        )
    try:
        status_msg = await callback.message.reply(status_text, parse_mode="Markdown")
    except TelegramBadRequest:
        plain_text = status_text.replace("**", "").replace("*", "").replace("`", "")
        status_msg = await callback.message.reply(plain_text, parse_mode=None)

    job = DownloadJob.create(
        user_id=user_id,
        chat_id=chat_id,
        url=story_url,
        content_type='story',
        shortcode=username,
        download_db_id=dl_record_id,
        is_group=is_group,
        media_format="story",
        quota_cost=quota_needed
    )
    job.status_message_id = status_msg.message_id
    await queue_manager.enqueue_job(job)


@router.callback_query(F.data.startswith("get_new_stories:"))
async def cb_get_new_stories(callback: CallbackQuery, bot: Bot):
    """Triggered when user clicks 'مشاهده فقط استوری جدید' on a story notification."""
    if not account_pool.has_connected_account():
        await callback.answer(
            "⚠️ بخش استوری موقتاً غیرفعال است (اکانت متصل ندارد).",
            show_alert=True
        )
        return

    username = callback.data.split(":", 1)[1].strip().lstrip('@')
    user_id = callback.from_user.id
    chat_id = callback.message.chat.id
    is_group = (callback.message.chat.type in ["group", "supergroup"])

    if not is_group:
        unjoined = await get_unjoined_channels(bot, user_id)
        if unjoined:
            kb = get_force_join_keyboard(unjoined)
            await callback.message.reply(get_clean_join_message(), reply_markup=kb, parse_mode="Markdown")
            await callback.answer("⚠️ لطفاً ابتدا در کانال عضو شوید.", show_alert=True)
            return

    story_url = f"https://www.instagram.com/stories/{username}/"

    from bot.services.story_monitor import story_monitor_service
    new_story_ids = story_monitor_service.get_latest_new_stories(username)
    if not new_story_ids:
        # Fallback to newest story
        new_story_ids = ['__NEWEST__']

    async with get_db_session() as session:
        dyn = await crud.get_dynamic_story_settings(session)
        quota_needed = dyn["story_quota_cost"]
        max_profiles = dyn["max_story_profiles_per_day"]

        can_view, v_count, is_already_viewed = await crud.check_can_view_story_profile(
            session=session,
            user_id=user_id,
            target_username=username,
            max_allowed=max_profiles
        )
        if not can_view:
            await callback.answer(
                f"⚠️ شما امروز به سقف مشاهده استوری ({max_profiles} پیج مختلف) رسیده‌اید. فردا دوباره تلاش کنید.",
                show_alert=True
            )
            return

        free_repeat_setting = await crud.get_system_setting(
            session, "free_repeat_downloads_same_day", settings.FREE_REPEAT_DOWNLOADS_SAME_DAY
        )
        is_free_repeat_enabled = str(free_repeat_setting).lower() in ("true", "1", "yes")

        if is_already_viewed and is_free_repeat_enabled:
            quota_needed = 0

        if quota_needed > 0:
            has_quota = await crud.consume_download_quota(
                session=session,
                telegram_id=user_id,
                amount=quota_needed,
                default_daily=settings.DEFAULT_DAILY_QUOTA
            )
            if not has_quota:
                await callback.answer(
                    f"⚠️ برای مشاهده استوری‌ها به {quota_needed} سهمیه نیاز دارید. سهمیه شما کافی نیست!",
                    show_alert=True
                )
                return

        today_str = crud.get_utc_now().strftime("%Y-%m-%d")
        await crud.record_story_profile_view(session, user_id, username, today_str)

        dl_record = await crud.create_download_record(
            session=session,
            user_id=user_id,
            chat_id=chat_id,
            url=story_url,
            shortcode=username,
            content_type='story'
        )
        dl_record_id = dl_record.id

    await callback.answer("⏳ در حال ثبت در صف دانلود...")
    is_worker_free = queue_manager.is_worker_available()
    queued_ahead = queue_manager.get_queued_count()
    downloading_count = queue_manager.get_active_downloading_count()
    total_ahead = queued_ahead + downloading_count
    queue_pos = total_ahead + 1

    safe_user = safe_markdown(username)
    if not is_worker_free or total_ahead > 0:
        status_text = (
            f"📥 **در صف دانلود قرار گرفتید!**\n\n"
            f"📸 استوری جدید: **@{safe_user}**\n"
            f"👥 موقعیت شما: **نفر {queue_pos} در صف انتظار**\n"
            f"⏱ وضعیت: **در نوبت استخراج و پردازش**\n\n"
            f"⚠️ **توجه:** لطفاً تا اتمام دانلود و ارسال صبور باشید و دستور دیگری نفرستید."
        )
    else:
        status_text = (
            f"📸 دریافت استوری جدید @{safe_user}\n"
            f"⚡️ **نوبت شماست!**\n\n"
            f"⏳ در حال استخراج و دانلود فقط استوری‌های جدید...\n"
            f"⚠️ لطفاً تا ارسال فایل‌ها صبور باشید."
        )
    try:
        status_msg = await callback.message.reply(status_text, parse_mode="Markdown")
    except TelegramBadRequest:
        plain_text = status_text.replace("**", "").replace("*", "").replace("`", "")
        status_msg = await callback.message.reply(plain_text, parse_mode=None)

    job = DownloadJob.create(
        user_id=user_id,
        chat_id=chat_id,
        url=story_url,
        content_type='story',
        shortcode=username,
        download_db_id=dl_record_id,
        is_group=is_group,
        media_format="story",
        quota_cost=quota_needed,
        target_story_ids=new_story_ids
    )
    job.status_message_id = status_msg.message_id
    await queue_manager.enqueue_job(job)


@router.callback_query(F.data.startswith("get_audio:"))
async def cb_get_audio(callback: CallbackQuery, bot: Bot):
    """Deliver extracted audio track for a video (from cache or extracted on-demand)."""
    raw_key = callback.data.split(":", 1)[1]
    chat_id = callback.message.chat.id
    bot_user = settings.BOT_USERNAME

    target_url = None
    target_shortcode = None
    target_content_type = None
    cache_key = None
    cached = None
    caption = ""

    async with get_db_session() as session:
        # Check if raw_key is a download_db_id
        if raw_key.isdigit():
            dl = await crud.get_download_by_id(session, int(raw_key))
            if dl:
                target_url = dl.url
                target_shortcode = dl.shortcode
                target_content_type = dl.content_type
                caption = dl.caption or ""
                cache_key = f"{dl.content_type}:{dl.shortcode}" if dl.shortcode else None

        if not cache_key:
            cache_key = raw_key

        # Check media cache
        cached = await crud.get_cached_media(session, cache_key)
        if (not cached or not cached.audio_file_id) and not cache_key.startswith(("reel:", "post:", "tv:", "story:", "tiktok:", "reddit:", "pinterest:")):
            for prefix in ("reel:", "post:", "tv:", "tiktok:", "reddit:"):
                cand = await crud.get_cached_media(session, f"{prefix}{cache_key}")
                if cand:
                    cached = cand
                    cache_key = f"{prefix}{cache_key}"
                    break

        if cached:
            if not target_content_type:
                target_content_type = cached.content_type
            if not target_url:
                c_type = cached.content_type if cached.content_type in ('reel', 'post', 'tv') else 'reel'
                sc = cache_key.split(':', 1)[-1]
                target_url = f"https://www.instagram.com/{c_type}/{sc}/"
                target_shortcode = sc
            if not caption and cached.caption:
                caption = cached.caption

        # 1. Instant delivery if already cached
        if cached and cached.audio_file_id:
            await callback.answer("🎵 در حال ارسال فایل صوتی...")
            audio_caption = (
                f"🎵 *صدای استخراج شده از ویدیو*\n\n"
                f"🆔 @{bot_user}"
            ) if bot_user else "🎵 *صدای استخراج شده از ویدیو*"
            await bot.send_audio(
                chat_id=chat_id,
                audio=cached.audio_file_id,
                title=brand_title("صدای ویدیو", bot_user),
                performer=f"دانلودچی | @{bot_user}" if bot_user else "دانلودچی",
                caption=audio_caption,
                parse_mode="Markdown"
            )
            return

    # 2. Extract on demand
    if not target_url:
        sc = raw_key.split(':', 1)[-1]
        target_url = f"https://www.instagram.com/reel/{sc}/"
        target_shortcode = sc

    await callback.answer("⏳ در حال استخراج فایل صوتی (MP3)...")
    wait_msg = await callback.message.reply(
        "🎵 **در حال استخراج و تبدیل صدای ویدیو به MP3...**\n\n"
        "⏳ لطفاً چند لحظه صبر کنید، فایل صوتی آماده می‌شود.",
        parse_mode="Markdown"
    )

    from bot.downloader.instagram import downloader
    from bot.downloader.audio import extract_audio_from_video
    from aiogram.types import FSInputFile

    result = None
    try:
        async with asyncio.timeout(90.0):
            result = await downloader.download(target_url)
            if not result or not result.success or not result.items:
                await wait_msg.edit_text("❌ متأسفانه دریافت و دانلود این ویدیو برای استخراج صدا ممکن نشد.")
                return

            video_item = next((it for it in result.items if it.media_type == 'video'), None)
            if not video_item or not video_item.file_path or not video_item.file_path.exists():
                await wait_msg.edit_text("❌ این محتوا ویدیو نیست یا فاقد صدای قابل استخراج است.")
                return

            mp3_filename = brand_filename(f"{target_shortcode or 'audio'}.mp3", bot_user)
            audio_path = await extract_audio_from_video(video_item.file_path)
            if not audio_path or not audio_path.exists():
                await wait_msg.edit_text("❌ خطا در استخراج فایل صوتی از ویدیو.")
                return

            audio_file = FSInputFile(audio_path, filename=mp3_filename)
            audio_caption = (
                f"🎵 *صدای استخراج شده از ویدیو*\n\n"
                f"🆔 @{bot_user}"
            ) if bot_user else "🎵 *صدای استخراج شده از ویدیو*"

            sent_msg = await bot.send_audio(
                chat_id=chat_id,
                audio=audio_file,
                title=brand_title("صدای ویدیو", bot_user),
                performer=f"دانلودچی | @{bot_user}" if bot_user else "دانلودچی",
                caption=audio_caption,
                parse_mode="Markdown"
            )

            # Cache audio_file_id for future instant requests
            if sent_msg.audio and cache_key:
                async with get_db_session() as session:
                    cached_rec = await crud.get_cached_media(session, cache_key)
                    if cached_rec:
                        cached_rec.audio_file_id = sent_msg.audio.file_id
                        await session.flush()
                    else:
                        await crud.save_media_cache(
                            session=session,
                            cache_key=cache_key,
                            content_type=target_content_type or 'reel',
                            media_data=[],
                            caption=caption or result.caption,
                            audio_file_id=sent_msg.audio.file_id
                        )

            try:
                await wait_msg.delete()
            except Exception:
                pass

    except TimeoutError:
        logger.warning(f"Audio extraction timed out (90s) for {target_url}")
        try:
            await wait_msg.edit_text("⏳ زمان پردازش فایل صوتی به پایان رسید. لطفاً مجدداً تلاش کنید.")
        except Exception:
            pass
    except Exception as e:
        logger.error(f"Error extracting audio for {target_url}: {e}", exc_info=True)
        try:
            await wait_msg.edit_text("❌ خطا در استخراج و ارسال فایل صوتی رخ داد.")
        except Exception:
            pass
    finally:
        if result:
            result.cleanup()


@router.callback_query(F.data.startswith("show_hl:"))
async def cb_show_hl(callback: CallbackQuery):
    """Shows highlights tray for a user profile."""
    if not account_pool.has_connected_account():
        await callback.answer(
            "⚠️ بخش هایلایت موقتاً غیرفعال است (اکانت متصل ندارد). دانلود پست، ریلز و پروفایل فعال است!",
            show_alert=True
        )
        return

    username = callback.data.split(":", 1)[1].strip().lstrip('@')
    await callback.answer("⏳ در حال دریافت لیست هایلایت‌ها...")
    highlights = await downloader.get_user_highlights(username)
    if not highlights:
        await callback.message.reply(f"❌ هیچ هایلایت فعالی برای پیج @{username} یافت نشد یا پیج خصوصی است.")
        return

    rows = []
    for h in highlights[:15]:
        h_title = h['title'] or "هایلایت"
        h_cnt = h.get('media_count', 0)
        btn_label = f"🌟 {h_title} ({h_cnt} استوری)" if h_cnt else f"🌟 {h_title}"
        rows.append([
            InlineKeyboardButton(
                text=btn_label,
                callback_data=f"dl_hl:{h['id']}"
            )
        ])
    await safe_reply(
        callback.message,
        f"🌟 **هایلایت‌های پیج @{safe_markdown(username)}:**\n\n"
        f"تعداد هایلایت‌ها: **{len(highlights)} عدد**\n"
        "برای دانلود، هایلایت مورد نظر را لمس کنید:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows)
    )


@router.callback_query(F.data.startswith("dl_hl:"))
async def cb_dl_hl(callback: CallbackQuery, bot: Bot):
    """Queues a selected highlight for download."""
    if not account_pool.has_connected_account():
        await callback.answer(
            "⚠️ بخش هایلایت موقتاً غیرفعال است (اکانت متصل ندارد).",
            show_alert=True
        )
        return

    highlight_id = callback.data.split(":", 1)[1]
    if not highlight_id.startswith("highlight:"):
        highlight_id = f"highlight:{highlight_id}"

    user_id = callback.from_user.id
    chat_id = callback.message.chat.id
    is_group = (callback.message.chat.type in ["group", "supergroup"])

    if not is_group:
        unjoined = await get_unjoined_channels(bot, user_id)
        if unjoined:
            kb = get_force_join_keyboard(unjoined)
            await callback.message.reply(get_clean_join_message(), reply_markup=kb, parse_mode="Markdown")
            await callback.answer("⚠️ لطفاً ابتدا در کانال عضو شوید.", show_alert=True)
            return

    hl_url = f"https://www.instagram.com/stories/highlights/{highlight_id.replace('highlight:', '')}/"

    async with get_db_session() as session:
        user_settings = await crud.get_user_settings(session, user_id)
        free_repeat_setting = await crud.get_system_setting(
            session, "free_repeat_downloads_same_day", settings.FREE_REPEAT_DOWNLOADS_SAME_DAY
        )
        is_free_repeat_enabled = str(free_repeat_setting).lower() in ("true", "1", "yes")

        is_dl_today = False
        if is_free_repeat_enabled:
            is_dl_today = await crud.has_user_downloaded_today(session, user_id, hl_url, highlight_id)

        quota_needed = 0 if is_dl_today else 1

        if quota_needed > 0:
            has_quota = await crud.consume_download_quota(
                session=session,
                telegram_id=user_id,
                amount=quota_needed,
                default_daily=settings.DEFAULT_DAILY_QUOTA
            )
            if not has_quota:
                quota_msg = get_quota_exceeded_message(
                    bot_username=settings.BOT_USERNAME,
                    user_id=user_id,
                    reward_amount=settings.DEFAULT_REFERRAL_REWARD
                )
                quota_kb = get_quota_exceeded_keyboard(settings.BOT_USERNAME, user_id)
                await callback.message.reply(
                    quota_msg,
                    reply_markup=quota_kb,
                    parse_mode="Markdown"
                )
                await callback.answer("⚠️ سهمیه دانلود شما به پایان رسیده است!", show_alert=True)
                return

        dl_record = await crud.create_download_record(
            session=session,
            user_id=user_id,
            chat_id=chat_id,
            url=hl_url,
            shortcode=highlight_id,
            content_type='highlight'
        )
        dl_record_id = dl_record.id

    await callback.answer("⏳ در حال اضافه شدن به صف دانلود...")
    is_worker_free = queue_manager.is_worker_available()
    queued_ahead = queue_manager.get_queued_count()
    downloading_count = queue_manager.get_active_downloading_count()
    total_ahead = queued_ahead + downloading_count
    queue_pos = total_ahead + 1

    free_badge = "\n🎁 **دانلود مجدد امروز: رایگان (بدون کسر سهمیه)**\n" if is_dl_today else ""

    if not is_worker_free or total_ahead > 0:
        status_text = (
            f"📥 **در صف دانلود قرار گرفتید!**\n{free_badge}\n"
            f"🌟 دریافت هایلایت\n"
            f"👥 موقعیت شما: **نفر {queue_pos} در صف انتظار**\n"
            f"⏱ وضعیت: **در نوبت پردازش خودکار**\n\n"
            f"⚠️ **توجه:** لطفاً تا آماده‌سازی و ارسال هایلایت صبور باشید و دستور دیگری نفرستید."
        )
    else:
        status_text = (
            f"🌟 دریافت هایلایت\n"
            f"⚡️ **نوبت شماست!**{free_badge}\n\n"
            f"⏳ در حال استخراج و آماده‌سازی تمام استوری‌های این هایلایت...\n"
            f"⚠️ لطفاً تا ارسال فایل‌ها صبور باشید."
        )
    try:
        status_msg = await callback.message.reply(status_text, parse_mode="Markdown")
    except TelegramBadRequest:
        plain_text = status_text.replace("**", "").replace("*", "").replace("`", "")
        status_msg = await callback.message.reply(plain_text, parse_mode=None)

    job = DownloadJob.create(
        user_id=user_id,
        chat_id=chat_id,
        url=hl_url,
        content_type='highlight',
        shortcode=highlight_id,
        download_db_id=dl_record_id,
        is_group=is_group,
        media_format=user_settings.get('default_format', 'video'),
        quota_cost=quota_needed,
        send_as_file=user_settings.get('send_as_file', False),
        include_caption=user_settings.get('include_caption', True)
    )
    job.status_message_id = status_msg.message_id
    await queue_manager.enqueue_job(job)


@router.callback_query(F.data.startswith("get_caption:"))
async def cb_get_caption(callback: CallbackQuery):
    """Sends clean, copyable Instagram caption text."""
    raw_val = callback.data.split(":", 1)[1] if ":" in callback.data else ""
    dl_id = None
    target_shortcode = None
    if raw_val.isdigit():
        dl_id = int(raw_val)
    elif raw_val:
        target_shortcode = raw_val
    else:
        await callback.answer("خطا در شناسه دانلود.", show_alert=True)
        return

    caption = None
    async with get_db_session() as session:
        dl = None
        if dl_id:
            dl = await crud.get_download_by_id(session, dl_id)
            if dl and dl.caption and dl.caption.strip():
                caption = dl.caption.strip()

        # Fallback 1: Search MediaCache using shortcode
        scode = (dl.shortcode if dl else None) or target_shortcode
        if not caption and scode:
            content_type = dl.content_type if dl else 'reel'
            for ckey in [
                f"{content_type}:{scode}", f"reel:{scode}", f"post:{scode}",
                f"tiktok:{scode}", f"pinterest:{scode}", f"reddit:{scode}",
                f"file:reel:{scode}", f"file:post:{scode}"
            ]:
                cached = await crud.get_cached_media(session, ckey)
                if cached and cached.caption and cached.caption.strip():
                    caption = cached.caption.strip()
                    if dl:
                        await crud.update_download_status(session, dl.id, "COMPLETED", caption=caption)
                    break

        # Fallback 2: Search other completed download records with the same shortcode or url
        if not caption and (scode or (dl and dl.url)):
            from bot.database.models import Download
            from sqlalchemy import select, desc
            stmt = select(Download.caption).where(
                Download.caption.isnot(None),
                Download.caption != ""
            )
            if scode:
                stmt = stmt.where(Download.shortcode == scode)
            elif dl and dl.url:
                clean_u = dl.url.split('?')[0].rstrip('/')
                stmt = stmt.where(Download.url.like(f"%{clean_u}%"))
            stmt = stmt.order_by(desc(Download.id)).limit(1)
            other_cap = (await session.execute(stmt)).scalar_one_or_none()
            if other_cap and other_cap.strip():
                caption = other_cap.strip()
                if dl:
                    await crud.update_download_status(session, dl.id, "COMPLETED", caption=caption)

    if not caption or not caption.strip():
        await callback.answer("این پست متاسفانه فاقد متن کپشن است.", show_alert=True)
        return

    clean_caption = caption.strip()
    escaped = html.escape(clean_caption)
    msg_text = (
        "📝 <b>متن کامل کپشن:</b>\n\n"
        f"<code>{escaped}</code>\n\n"
        "💡 <i>با یک‌بار لمس متن بالا، کل کپشن در کلیپ‌بورد کپی می‌شود.</i>"
    )
    await callback.message.reply(msg_text, parse_mode="HTML")
    await callback.answer()


# In-memory cooldown tracking to prevent duplicate "send_as_doc" clicks
_doc_requests_cooldown: dict[tuple[int, int], float] = {}
DOC_REQUEST_COOLDOWN_SECONDS = 60.0


@router.callback_query(F.data.startswith("send_as_doc:"))
async def cb_send_as_doc(callback: CallbackQuery, bot: Bot):
    """Downloads and sends raw uncompressed file document without quality loss."""
    try:
        dl_id = int(callback.data.split(":", 1)[1])
    except (ValueError, IndexError):
        await callback.answer("خطا در شناسه دانلود.", show_alert=True)
        return

    user_id = callback.from_user.id
    now = time.time()

    # Periodic cleanup of expired entries
    if len(_doc_requests_cooldown) > 1000:
        cutoff = now - DOC_REQUEST_COOLDOWN_SECONDS
        _doc_requests_cooldown.clear()

    # Check cooldown before any async operation to prevent race condition clicks
    last_req_time = _doc_requests_cooldown.get((user_id, dl_id), 0.0)
    if now - last_req_time < DOC_REQUEST_COOLDOWN_SECONDS:
        await callback.answer("⚠️ درخواست ارسال فایل برای این مورد قبلاً ثبت شده است. لطفاً منتظر بمانید.", show_alert=True)
        return

    _doc_requests_cooldown[(user_id, dl_id)] = now

    async with get_db_session() as session:
        dl = await crud.get_download_by_id(session, dl_id)
        if not dl or not dl.url:
            _doc_requests_cooldown.pop((user_id, dl_id), None)
            await callback.answer("❌ اطلاعات دانلود یافت نشد.", show_alert=True)
            return

        # Copy values into local vars before session closes to avoid any lazy-load issues
        dl_url = dl.url
        dl_shortcode = dl.shortcode
        dl_content_type = dl.content_type
        dl_caption = dl.caption

        doc_dl = await crud.create_download_record(
            session=session,
            user_id=user_id,
            chat_id=callback.message.chat.id,
            url=dl_url,
            shortcode=dl_shortcode,
            content_type=dl_content_type,
            caption=dl_caption
        )
        doc_dl_id = doc_dl.id

    # Prevent the user from spamming this button and creating multiple free jobs
    if queue_manager.is_url_processing(dl_url):
        await callback.answer("⚠️ این فایل در حال حاضر در صف پردازش است. لطفاً صبر کنید.", show_alert=True)
        return

    await callback.answer("📁 در حال اضافه شدن به صف ارسال فایل...")
    is_worker_free = queue_manager.is_worker_available()
    queued_ahead = queue_manager.get_queued_count()
    downloading_count = queue_manager.get_active_downloading_count()
    total_ahead = queued_ahead + downloading_count
    queue_pos = total_ahead + 1

    if not is_worker_free or total_ahead > 0:
        status_text = (
            f"📥 **در صف پردازش قرار گرفتید!**\n\n"
            f"📁 ارسال نسخه فایل اصلی (بدون افت کیفیت)\n"
            f"👥 موقعیت شما: **نفر {queue_pos} در صف انتظار**\n\n"
            f"⚠️ **توجه:** لطفاً تا ارسال فایل صبور باشید و دستور دیگری نفرستید."
        )
    else:
        status_text = (
            "📁 **در حال ارسال نسخه فایل داکیومنت (کیفیت ۱۰۰٪ اورجینال)...**\n\n"
            "⏳ فایل به صورت خام و بدون افت کیفیت تلگرام برای شما ارسال می‌شود."
        )
    status_msg = await callback.message.reply(status_text, parse_mode="Markdown")

    job = DownloadJob.create(
        user_id=user_id,
        chat_id=callback.message.chat.id,
        url=dl_url,
        content_type=dl_content_type,
        shortcode=dl_shortcode,
        download_db_id=doc_dl_id,
        is_group=False,
        media_format="video",
        quota_cost=0,  # Free: already paid quota on initial download
        send_as_file=True,
        include_caption=True
    )
    job.status_message_id = status_msg.message_id
    await queue_manager.enqueue_job(job)


@router.callback_query(F.data == "noop")
async def cb_noop(callback: CallbackQuery):
    await callback.answer()
