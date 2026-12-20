import hashlib
import json
import re
from collections import OrderedDict
from typing import List, Optional
from aiogram import Router
from aiogram.types import (
    InlineQuery, InlineQueryResultArticle, InputTextMessageContent,
    InlineQueryResultCachedPhoto, InlineQueryResultCachedVideo, InlineQueryResultCachedAudio,
    InlineKeyboardMarkup
)
from bot.config import settings
from bot.downloader.extractor import (
    extract_supported_url, parse_supported_url,
    INSTAGRAM_URL_PATTERN, USERNAME_REGEX, NON_PROFILE_KEYWORDS
)
from bot.downloader.spotify import spotify_downloader
from bot.database.session import get_db_session
from bot.database import crud
from bot.utils.keyboards import ikb_btn
from bot.utils.telegram_helpers import safe_md

router = Router(name="inline_router")

# Bounded short-token store for arbitrary URLs (SoundCloud slugs, short share links, etc.)
# Ensures Telegram /start deep links always stay well under the 64-character limit!
_INLINE_URL_STORE: "OrderedDict[str, str]" = OrderedDict()
_MAX_INLINE_STORE = 4000


def register_inline_url(url: str) -> str:
    """Stores a full URL under a compact 12-char token for Telegram /start deep linking."""
    token = hashlib.md5(url.encode("utf-8")).hexdigest()[:12]
    _INLINE_URL_STORE[token] = url
    _INLINE_URL_STORE.move_to_end(token)
    while len(_INLINE_URL_STORE) > _MAX_INLINE_STORE:
        _INLINE_URL_STORE.popitem(last=False)
    return token


def resolve_inline_token(token: str) -> Optional[str]:
    """Resolves a short inline deep-link token back to its exact original URL."""
    return _INLINE_URL_STORE.get(token)


TYPE_LABELS = {
    'reel': '🎬 ریلز اینستاگرام',
    'post': '🖼 پست اینستاگرام',
    'story': '📸 استوری اینستاگرام',
    'highlight': '🌟 هایلایت اینستاگرام',
    'profile': '👤 عکس پروفایل اینستاگرام',
    'carousel': '📦 آلبوم اینستاگرام',
    'share': '📸 محتوای اینستاگرام',
    'spotify': '🎧 آهنگ اسپاتیفای',
    'music': '🎵 موزیک',
    'tiktok': '🎵 ویدیو تیک‌تاک (بدون واترمارک)',
    'pinterest': '📌 محتوای پینترست',
    'soundcloud': '☁️ آهنگ ساندکلود',
    'reddit': '👽 پست ردیت',
}


def _fmt_duration(sec: int) -> str:
    if not sec or sec <= 0:
        return ""
    m, s = divmod(int(sec), 60)
    return f"{m}:{s:02d}"


def _build_cached_result(cache_key: str, cached, bot_username: str):
    """Converts a MediaCache row into a direct InlineQueryResultCached* if possible."""
    try:
        media_list = json.loads(cached.media_data_json or "[]")
        if not media_list:
            return None
        first_media = media_list[0]
        f_id = first_media.get('file_id')
        m_type = first_media.get('type')
        cap = (cached.caption or f"✅ دانلود شده با @{bot_username}")[:1000]
        label = TYPE_LABELS.get(cached.content_type, "محتوا")

        if m_type == 'video' and f_id:
            return InlineQueryResultCachedVideo(
                id=hashlib.md5(f"v_{cache_key}_{f_id}".encode()).hexdigest(),
                video_file_id=f_id,
                title=f"⚡ ارسال مستقیم {label}",
                description=(cached.caption or "ارسال فوری از کش")[:70],
                caption=cap
            )
        if m_type == 'photo' and f_id:
            return InlineQueryResultCachedPhoto(
                id=hashlib.md5(f"p_{cache_key}_{f_id}".encode()).hexdigest(),
                photo_file_id=f_id,
                title=f"⚡ ارسال مستقیم {label}",
                description=(cached.caption or "ارسال فوری از کش")[:70],
                caption=cap
            )
        if m_type == 'audio' and f_id:
            return InlineQueryResultCachedAudio(
                id=hashlib.md5(f"au_{cache_key}_{f_id}".encode()).hexdigest(),
                audio_file_id=f_id,
                caption=cap
            )
    except Exception:
        return None
    return None


def _build_deep_link(bot_username: str, content_type: str, shortcode: Optional[str], url: str) -> str:
    """Builds a safe <=64-char Telegram deep link that works for ALL 6 platforms."""
    # For SoundCloud slugs or short share URLs, use compact token store for exact URL fidelity
    needs_token = content_type in ('soundcloud', 'share', 'spotify_short') or any(
        h in url.lower() for h in ('vm.tiktok.com', 'vt.tiktok.com', 'tiktok.com/t/', 'pin.it/', 'on.soundcloud.com', '/s/')
    )
    if needs_token or not shortcode:
        tok = register_inline_url(url)
        return f"https://t.me/{bot_username}?start=dlx_{tok}"

    safe_sc = shortcode.replace(":", ".")
    param = f"ig_{content_type}_{safe_sc}"
    if len(param) > 64:
        tok = register_inline_url(url)
        param = f"dlx_{tok}"
    return f"https://t.me/{bot_username}?start={param}"


@router.inline_query()
async def inline_query_handler(inline_query: InlineQuery):
    query_text = (inline_query.query or "").strip()
    user_id = inline_query.from_user.id
    bot_user = settings.BOT_USERNAME or "bot"

    # ── 1. EMPTY QUERY: Show user's recent cached downloads + sleek quick guide ──
    if not query_text:
        results: List = []
        seen_ids = set()

        # Pull up to 3 recent cached downloads by this user for 1-tap resending!
        try:
            async with get_db_session() as session:
                recent = await crud.get_user_download_history(session, user_id, limit=6)
                for dl in recent:
                    if len(results) >= 3:
                        break
                    if dl.status != "COMPLETED" or not dl.shortcode:
                        continue
                    ck = f"{dl.content_type}:{dl.shortcode}"
                    cached = await crud.get_cached_media(session, ck)
                    if not cached:
                        cached = await crud.get_cached_media(session, dl.shortcode)
                    if cached:
                        item = _build_cached_result(ck, cached, bot_user)
                        if item and item.id not in seen_ids:
                            seen_ids.add(item.id)
                            results.append(item)
        except Exception:
            pass

        results.extend([
            InlineQueryResultArticle(
                id=hashlib.md5(b"help_multi_platform").hexdigest(),
                title="🌐 دانلود هوشمند از ۶ پلتفرم",
                description="لینک اینستا، تیک‌تاک، اسپاتیفای، پینترست، ساندکلود یا ردیت را اینجا پیست کنید",
                input_message_content=InputTextMessageContent(
                    message_text=(
                        "🚀 *ربات هوشمند دانلودچی*\n\n"
                        "پشتیبانی خودکار از **اینستاگرام، تیک‌تاک، اسپاتیفای، پینترست، ساندکلود و ردیت**!\n\n"
                        f"👉 کافیست بنویسید: `@{bot_user} <لینک یا نام آهنگ>`"
                    ),
                    parse_mode="Markdown"
                ),
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    ikb_btn(text="🚀 ورود به ربات دانلودچی", url=f"https://t.me/{bot_user}", style="primary")
                ]])
            ),
            InlineQueryResultArticle(
                id=hashlib.md5(b"help_music_search").hexdigest(),
                title="🎧 جستجوی مستقیم آهنگ (جدید!)",
                description=f"نام آهنگ یا خواننده را تایپ کنید — مثال: @{bot_user} shadmehr taghdir",
                input_message_content=InputTextMessageContent(
                    message_text=(
                        "🎧 *جستجوی سریع موزیک در تلگرام*\n\n"
                        f"در هر چتی نام آهنگ را جلوی `@{bot_user}` تایپ کنید و فایل MP3 با کاور اصلی تحویل بگیرید!"
                    ),
                    parse_mode="Markdown"
                ),
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    ikb_btn(text="🔎 جستجوی آهنگ همینجا", switch_inline_query_current_chat="shadmehr ", style="success")
                ]])
            ),
            InlineQueryResultArticle(
                id=hashlib.md5(b"help_ig_profile").hexdigest(),
                title="👤 پروفایل HD و استوری اینستاگرام",
                description=f"آیدی پیج را با @ بنویسید — مثال: @{bot_user} @natgeo",
                input_message_content=InputTextMessageContent(
                    message_text=(
                        "📸 برای دریافت عکس پروفایل HD یا استوری‌های فعال، آیدی پیج را همراه با `@` جلوی آیدی ربات بنویسید."
                    )
                ),
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    ikb_btn(text="🚀 باز کردن ربات", url=f"https://t.me/{bot_user}", style="primary")
                ]])
            ),
        ])
        await inline_query.answer(results, cache_time=5, is_personal=True)
        return

    # ── 2. CHECK FOR EXPLICIT URL (Any of the 6 platforms!) ──
    has_http = bool(re.search(r'https?://', query_text, re.IGNORECASE))
    explicit_url = None
    if has_http:
        explicit_url = extract_supported_url(query_text)

    if explicit_url:
        content_type, shortcode = parse_supported_url(explicit_url)
        results = []

        # 2a. Respect per-platform admin toggle
        plat_key = crud.content_type_to_platform(content_type)
        async with get_db_session() as session:
            if plat_key and not await crud.is_platform_enabled(session, plat_key):
                _, p_label = crud.PLATFORM_META.get(plat_key, ("🌐", plat_key))
                await inline_query.answer([
                    InlineQueryResultArticle(
                        id=hashlib.md5(f"off_{plat_key}".encode()).hexdigest(),
                        title=f"⛔ دانلود از {p_label} موقتاً غیرفعال است",
                        description="مدیر ربات این پلتفرم را موقتاً غیرفعال کرده است.",
                        input_message_content=InputTextMessageContent(
                            message_text=f"⚠️ دانلود از **{p_label}** موقتاً غیرفعال است.",
                            parse_mode="Markdown"
                        ),
                    )
                ], cache_time=10, is_personal=True)
                return

        # 2b. Check MediaCache for instant direct delivery
        async with get_db_session() as session:
            cached = None
            cache_key = shortcode or explicit_url
            candidate_keys = []
            if shortcode:
                candidate_keys.extend([
                    f"{content_type}:{shortcode}",
                    f"reel:{shortcode}",
                    f"post:{shortcode}",
                    f"profile:{shortcode}",
                    f"spotify:{shortcode}",
                    f"tiktok:{shortcode}",
                    f"pinterest:{shortcode}",
                    f"soundcloud:{shortcode}",
                    f"reddit:{shortcode}",
                    shortcode,
                ])
            else:
                candidate_keys.append(explicit_url)
            for ck in candidate_keys:
                cached = await crud.get_cached_media(session, ck)
                if cached:
                    cache_key = ck
                    break

            if cached:
                direct_item = _build_cached_result(cache_key, cached, bot_user)
                if direct_item:
                    results.append(direct_item)
                if cached.audio_file_id and (not direct_item or not isinstance(direct_item, InlineQueryResultCachedAudio)):
                    results.append(InlineQueryResultCachedAudio(
                        id=hashlib.md5(f"a_{cache_key}_{cached.audio_file_id}".encode()).hexdigest(),
                        audio_file_id=cached.audio_file_id,
                        caption="🎵 صدای استخراج‌شده | دانلودچی"
                    ))

        # 2b. Colored 1-tap deep-link action card
        deep_link = _build_deep_link(bot_user, content_type, shortcode, explicit_url)
        label = TYPE_LABELS.get(content_type, "محتوا")
        results.append(InlineQueryResultArticle(
            id=hashlib.md5(f"dl_{explicit_url}".encode()).hexdigest(),
            title=f"⚡ دانلود {label}",
            description=f"ارسال کارت دانلود فوری ({explicit_url[:48]})",
            input_message_content=InputTextMessageContent(
                message_text=(
                    f"📥 *درخواست دانلود {label}*\n\n"
                    f"🔗 لینک: `{explicit_url}`\n\n"
                    "👇 برای دریافت فایل با بالاترین کیفیت روی دکمه زیر بزنید:"
                ),
                parse_mode="Markdown"
            ),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                ikb_btn(text="⚡ دریافت مستقیم در ربات", url=deep_link, style="primary")
            ]])
        ))
        await inline_query.answer(results, cache_time=10, is_personal=True)
        return

    # ── 3. SMART TEXT MODE: @username (Instagram Profile) + Live Music Search! ──
    results = []
    cleaned = query_text.strip()
    is_explicit_at = cleaned.startswith("@")
    single_token = (" " not in cleaned and "\n" not in cleaned)
    u_match = USERNAME_REGEX.match(cleaned) if single_token else None
    is_valid_ig_handle = bool(
        u_match and u_match.group(1).lower() not in NON_PROFILE_KEYWORDS and not u_match.group(1).isdigit()
    )

    if is_valid_ig_handle:
        handle = u_match.group(1)
        ig_url = f"https://www.instagram.com/{handle}/"
        # Check cached profile avatar first
        try:
            async with get_db_session() as session:
                cached_p = await crud.get_cached_media(session, f"profile:{handle}")
                if cached_p:
                    p_res = _build_cached_result(f"profile:{handle}", cached_p, bot_user)
                    if p_res:
                        results.append(p_res)
        except Exception:
            pass

        deep_link = _build_deep_link(bot_user, "profile", handle, ig_url)
        results.append(InlineQueryResultArticle(
            id=hashlib.md5(f"prof_{handle}".encode()).hexdigest(),
            title=f"👤 پروفایل اینستاگرام @{handle}",
            description="دریافت عکس پروفایل HD، آمار پیج، استوری‌ها و هایلایت‌ها",
            input_message_content=InputTextMessageContent(
                message_text=(
                    f"👤 *پروفایل اینستاگرام* `@{handle}`\n\n"
                    "👇 برای دریافت عکس پروفایل HD و مشاهده استوری‌ها روی دکمه زیر بزنید:"
                ),
                parse_mode="Markdown"
            ),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                ikb_btn(text=f"📸 دریافت پروفایل @{handle}", url=deep_link, style="primary")
            ]])
        ))

    # Live Music Catalog Search (triggered for song names — e.g. "shadmehr taghdir", "blinding lights")
    spotify_enabled = True
    try:
        async with get_db_session() as session:
            spotify_enabled = await crud.is_platform_enabled(session, "spotify")
    except Exception:
        pass
    if spotify_enabled and not is_explicit_at and len(cleaned) >= 3:
        tracks = await spotify_downloader.search_music_catalog(cleaned, limit=5)
        for tr in tracks:
            tid = tr["track_id"]
            t_title = tr["title"]
            t_artist = tr["artist"]
            t_dur = _fmt_duration(tr.get("duration") or 0)
            desc = f"👤 {t_artist}" + (f"  •  ⏱ {t_dur}" if t_dur else "")
            deep_music = f"https://t.me/{bot_user}?start=ig_music_{tid}"

            article_kwargs = {
                "id": hashlib.md5(f"mu_{tid}".encode()).hexdigest(),
                "title": f"🎵 {t_title}",
                "description": desc,
                "input_message_content": InputTextMessageContent(
                    message_text=(
                        f"🎵 *{safe_md(t_title)}*\n"
                        f"👤 {safe_md(t_artist)}" + (f"\n⏱ {t_dur}" if t_dur else "") + "\n\n"
                        "👇 برای دریافت فایل کامل MP3 با کاور اصلی روی دکمه زیر بزنید:"
                    ),
                    parse_mode="Markdown"
                ),
                "reply_markup": InlineKeyboardMarkup(inline_keyboard=[[
                    ikb_btn(text="🎧 دانلود کامل MP3 (با کاور اصلی)", url=deep_music, style="success")
                ]]),
            }
            if tr.get("thumb_url"):
                article_kwargs["thumbnail_url"] = tr["thumb_url"]
            results.append(InlineQueryResultArticle(**article_kwargs))

    if not results:
        results.append(InlineQueryResultArticle(
            id=hashlib.md5(f"nomatch_{cleaned}".encode()).hexdigest(),
            title="🔎 نتیجه‌ای یافت نشد — لینک کامل را پیست کنید",
            description="می‌توانید لینک اینستا، تیک‌تاک، اسپاتیفای، پینترست، ساندکلود یا ردیت بفرستید",
            input_message_content=InputTextMessageContent(
                message_text=f"🤖 برای دانلود هوشمند وارد @{bot_user} شوید و لینک خود را بفرستید."
            ),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                ikb_btn(text="🚀 ورود به ربات", url=f"https://t.me/{bot_user}", style="primary")
            ]])
        ))

    await inline_query.answer(results, cache_time=15, is_personal=True)
