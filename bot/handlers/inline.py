import hashlib
import json
from aiogram import Router, F
from aiogram.types import (
    InlineQuery, InlineQueryResultArticle, InputTextMessageContent,
    InlineQueryResultCachedPhoto, InlineQueryResultCachedVideo, InlineQueryResultCachedAudio,
    InlineKeyboardMarkup, InlineKeyboardButton
)
from bot.config import settings
from bot.downloader.extractor import extract_supported_url, parse_supported_url
from bot.database.session import get_db_session
from bot.database import crud

router = Router(name="inline_router")

@router.inline_query()
async def inline_query_handler(inline_query: InlineQuery):
    query_text = inline_query.query.strip()
    url = extract_supported_url(query_text)

    if not url:
        # Show interactive help cards when no valid link is typed
        help_id1 = hashlib.md5("help_intro".encode()).hexdigest()
        help_id2 = hashlib.md5("help_profile".encode()).hexdigest()

        item1 = InlineQueryResultArticle(
            id=help_id1,
            title="📥 دانلود از اینستاگرام (ریلز، پست، استوری)",
            description="لینک اینستاگرام یا آیدی پیج (@username) را در ادامه بنویسید...",
            input_message_content=InputTextMessageContent(
                message_text=(
                    "🤖 *ربات دانلودچی — سریع‌ترین دانلودر اینستاگرام*\n\n"
                    "برای شروع کافیست وارد ربات شوید یا در هر چتی آیدی ربات را به همراه لینک بنویسید:\n"
                    f"👉 @{settings.BOT_USERNAME} <لینک اینستاگرام>"
                ),
                parse_mode="Markdown"
            ),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="🚀 ورود به ربات دانلودچی", url=f"https://t.me/{settings.BOT_USERNAME}")
            ]])
        )

        item2 = InlineQueryResultArticle(
            id=help_id2,
            title="👤 دریافت پروفایل و استوری‌های فعال",
            description=f"مثال: @{settings.BOT_USERNAME} cristiano",
            input_message_content=InputTextMessageContent(
                message_text=(
                    "📸 برای مشاهده عکس پروفایل با بالاترین کیفیت یا دانلود استوری‌های فعال، "
                    "کافیست آیدی پیج مورد نظر را به ربات بفرستید."
                )
            ),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="🔎 جستجو در ربات", url=f"https://t.me/{settings.BOT_USERNAME}")
            ]])
        )

        await inline_query.answer([item1, item2], cache_time=5, is_personal=True)
        return

    content_type, shortcode = parse_supported_url(url)
    cache_key = shortcode or url
    results = []

    # 1. Check cache for instant inline delivery (supports typed keys like reel:CODE, post:CODE, spotify:ID)
    async with get_db_session() as session:
        cached = None
        candidate_keys = []
        if shortcode:
            candidate_keys.extend([
                f"{content_type}:{shortcode}",
                f"reel:{shortcode}",
                f"post:{shortcode}",
                f"profile:{shortcode}",
                f"spotify:{shortcode}",
                shortcode,
            ])
        else:
            candidate_keys.append(url)
        for ck in candidate_keys:
            cached = await crud.get_cached_media(session, ck)
            if cached:
                cache_key = ck
                break
        if cached:
            try:
                media_list = json.loads(cached.media_data_json)
                if media_list:
                    first_media = media_list[0]
                    f_id = first_media.get('file_id')
                    m_type = first_media.get('type')
                    cap = cached.caption or f"✅ دانلود شده با @{settings.BOT_USERNAME}"

                    if m_type == 'video' and f_id:
                        v_result = InlineQueryResultCachedVideo(
                            id=hashlib.md5(f"v_{cache_key}_{f_id}".encode()).hexdigest(),
                            video_file_id=f_id,
                            title="🎬 ارسال مستقیم ویدیو / ریلز",
                            description=cap[:60] if cap else "دانلود مستقیم ویدیو",
                            caption=cap[:1000]
                        )
                        results.append(v_result)
                    elif m_type == 'photo' and f_id:
                        p_result = InlineQueryResultCachedPhoto(
                            id=hashlib.md5(f"p_{cache_key}_{f_id}".encode()).hexdigest(),
                            photo_file_id=f_id,
                            title="🖼 ارسال مستقیم عکس",
                            description=cap[:60] if cap else "دانلود مستقیم عکس",
                            caption=cap[:1000]
                        )
                        results.append(p_result)
                    elif m_type == 'audio' and f_id:
                        a_direct = InlineQueryResultCachedAudio(
                            id=hashlib.md5(f"sp_{cache_key}_{f_id}".encode()).hexdigest(),
                            audio_file_id=f_id,
                            caption=cap[:1000]
                        )
                        results.append(a_direct)

                # If audio is cached, offer inline audio
                if cached.audio_file_id:
                    a_result = InlineQueryResultCachedAudio(
                        id=hashlib.md5(f"a_{cache_key}_{cached.audio_file_id}".encode()).hexdigest(),
                        audio_file_id=cached.audio_file_id,
                        caption="🎵 صدای استخراج‌شده | دانلودچی"
                    )
                    results.append(a_result)
            except Exception:
                pass

    # 2. Offer instant deep-linking to process in the bot
    # NOTE: Telegram /start param max = 64 chars. Encoding the full URL would exceed this.
    # So we pass just content_type + shortcode (always short), and reconstruct the canonical URL in the bot.
    # Format: "ig_{content_type}_{shortcode}"
    safe_shortcode = (shortcode or "").replace(":", ".")  # 'highlight:id' -> 'highlight.id'
    deep_param = f"ig_{content_type}_{safe_shortcode}"
    # Fallback: if for any reason param > 64 chars, truncate gracefully (shouldn't happen)
    if len(deep_param) > 64:
        deep_param = deep_param[:64]
    deep_link = f"https://t.me/{settings.BOT_USERNAME}?start={deep_param}"

    type_labels = {
        'reel': '🎬 ریلز اینستاگرام',
        'post': '📦 پست اینستاگرام',
        'story': '📸 استوری اینستاگرام',
        'profile': '👤 عکس پروفایل اینستاگرام',
        'carousel': '📑 آلبوم چندتایی اینستاگرام',
        'spotify': '🎵 آهنگ اسپاتیفای',
    }
    label = type_labels.get(content_type, "محتوای اینستاگرام")

    action_item = InlineQueryResultArticle(
        id=hashlib.md5(f"dl_{url}".encode()).hexdigest(),
        title=f"⚡ دانلود {label}",
        description=f"برای دریافت فایل با بالاترین کیفیت کلیک کنید ({url[:40]}...)",
        input_message_content=InputTextMessageContent(
            message_text=(
                f"📥 *درخواست دانلود {label}*\n\n"
                f"🔗 لینک: `{url}`\n\n"
                f"👇 برای پردازش فوری و تحویل فایل روی دکمه زیر کلیک کنید:"
            ),
            parse_mode="Markdown"
        ),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="⚡ دریافت مستقیم در ربات", url=deep_link)
        ]])
    )
    results.append(action_item)

    await inline_query.answer(results, cache_time=10, is_personal=True)
