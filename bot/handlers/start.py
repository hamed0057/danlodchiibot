import datetime
from aiogram import Router, F, Bot
from aiogram.filters import CommandStart, Command
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup

class UserDownloadFlow(StatesGroup):
    waiting_for_story = State()

from bot.config import settings
from bot.database.session import get_db_session
from bot.database import crud
from bot.downloader.account_pool import account_pool
from bot.downloader.instagram import NO_ACCOUNT_STORIES_MSG
from bot.utils.keyboards import (
    get_main_keyboard, get_admin_reply_keyboard, get_referral_keyboard,
    get_account_menu_keyboard, get_admin_main_keyboard,
    get_help_inline_keyboard, get_platforms_keyboard, get_ig_tools_keyboard,
    ikb_btn
)
from bot.utils.messages import (
    get_start_message, get_help_message, get_account_message,
    get_stats_message, get_referral_message, get_platform_guide_text
)
from bot.utils.telegram_helpers import safe_answer, safe_edit, safe_md

router = Router(name="start_router")


@router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext):
    await state.clear()
    is_adm = settings.is_admin(message.from_user.id)
    kb = get_admin_reply_keyboard() if is_adm else get_main_keyboard()
    await safe_answer(
        message,
        "✅ عملیات جاری لغو شد.\nهر زمان خواستید لینک هر پلتفرم پشتیبانی‌شده یا آیدی پیج اینستاگرام را بفرستید.",
        reply_markup=kb
    )

@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    user_id = message.from_user.id

    # Check if this is a deep link for inline download
    args = message.text.split()[1:] if message.text else []
    if args:
        param = args[0]

        # Short-token format from inline mode for any URL across all 6 platforms: dlx_{token}
        if param.startswith("dlx_"):
            try:
                from bot.handlers.inline import resolve_inline_token
                from bot.handlers.download import enqueue_download_url
                from bot.downloader.extractor import parse_supported_url
                resolved_u = resolve_inline_token(param[4:])
                if resolved_u:
                    ct, sc = parse_supported_url(resolved_u)
                    await enqueue_download_url(
                        bot=message.bot,
                        user_id=user_id,
                        chat_id=message.chat.id,
                        url=resolved_u,
                        content_type=ct,
                        shortcode=sc,
                        is_group=False,
                        reply_to_message_id=message.message_id
                    )
                    return
            except Exception:
                pass

        # Compact format: ig_{content_type}_{shortcode}
        if param.startswith("ig_"):
            parts = param[3:].split("_", 1)  # split after 'ig_' prefix: [content_type, shortcode]
            if len(parts) == 2:
                content_type_dl = parts[0]
                shortcode_dl = parts[1].replace(".", ":")  # restore 'highlight.id' -> 'highlight:id'

                # Reconstruct canonical URL for all supported platforms
                url_map = {
                    "reel": f"https://www.instagram.com/reel/{shortcode_dl}/",
                    "post": f"https://www.instagram.com/p/{shortcode_dl}/",
                    "tv": f"https://www.instagram.com/tv/{shortcode_dl}/",
                    "story": f"https://www.instagram.com/stories/{shortcode_dl}/",
                    "profile": f"https://www.instagram.com/{shortcode_dl}/",
                    "highlight": f"https://www.instagram.com/stories/highlights/{shortcode_dl.split(':')[-1]}/",
                    "spotify": f"https://open.spotify.com/track/{shortcode_dl}",
                    "music": f"music:{shortcode_dl}",
                    "tiktok": f"https://www.tiktok.com/t/{shortcode_dl}/" if not shortcode_dl.isdigit() else f"https://www.tiktok.com/@tiktok/video/{shortcode_dl}",
                    "pinterest": f"https://www.pinterest.com/pin/{shortcode_dl}/",
                    "reddit": f"https://www.reddit.com/comments/{shortcode_dl}/",
                }
                reconstructed_url = url_map.get(content_type_dl, f"https://www.instagram.com/p/{shortcode_dl}/")
                try:
                    from bot.handlers.download import enqueue_download_url
                    from bot.downloader.extractor import parse_supported_url
                    ct, sc = parse_supported_url(reconstructed_url)
                    await enqueue_download_url(
                        bot=message.bot,
                        user_id=user_id,
                        chat_id=message.chat.id,
                        url=reconstructed_url,
                        content_type=ct,
                        shortcode=sc,
                        is_group=False,
                        reply_to_message_id=message.message_id
                    )
                    return
                except Exception:
                    pass  # Fall through to welcome screen if something fails

        # Legacy format (base64 full URL): dl_{b64url}
        elif param.startswith("dl_"):
            import base64
            b64_str = param[3:]
            # Fix missing padding before decode
            padded = b64_str + "=" * (4 - len(b64_str) % 4) if len(b64_str) % 4 else b64_str
            try:
                url = base64.urlsafe_b64decode(padded.encode()).decode()
                from bot.handlers.download import enqueue_download_url
                from bot.downloader.extractor import parse_supported_url
                ct, sc = parse_supported_url(url)
                await enqueue_download_url(
                    bot=message.bot,
                    user_id=user_id,
                    chat_id=message.chat.id,
                    url=url,
                    content_type=ct,
                    shortcode=sc,
                    is_group=False,
                    reply_to_message_id=message.message_id
                )
                return
            except Exception:
                pass  # Fall through to welcome screen

    # AUTO-DETECT ADMIN
    if settings.is_admin(user_id):
        await safe_answer(
            message,
            "👑 **درود مدیر گرامی! به پنل مدیریت ربات دانلودچی خوش آمدید.**\n\n"
            "ربات شما را به صورت خودکار به عنوان **مدیر کل** شناسایی کرد.\n"
            "کیبورد ویژه مدیریت برای شما فعال شد تا با دکمه‌های کاربری تداخل نداشته باشد.\n\n"
            "_(اگر قصد تست ربات به عنوان کاربر عادی را دارید، دکمه «🔄 رفتن به حالت کاربر» را بزنید)_",
            reply_markup=get_admin_reply_keyboard()
        )
        await safe_answer(
            message,
            "⚡ **منوی اصلی پنل مدیریت:**",
            reply_markup=get_admin_main_keyboard()
        )
        return

    safe_name = safe_md(message.from_user.first_name or "دوست")
    await safe_answer(
        message,
        get_start_message(safe_name),
        reply_markup=get_main_keyboard(),
        disable_web_page_preview=True
    )


@router.message(Command("platforms"))
@router.message(F.text.in_({"🌐 پلتفرم‌ها", "🌐 پلتفرم‌ها و دانلود سریع", "🎬 دانلود ریلز و پست"}))
async def btn_download_guide(message: Message, state: FSMContext):
    await state.clear()
    await safe_answer(
        message,
        get_platform_guide_text("all", settings.BOT_USERNAME),
        reply_markup=get_platforms_keyboard("all"),
        disable_web_page_preview=True
    )


@router.callback_query(F.data == "show_platforms")
async def cb_show_platforms(callback: CallbackQuery):
    text = get_platform_guide_text("all", settings.BOT_USERNAME)
    kb = get_platforms_keyboard("all")
    res = await safe_edit(callback.message, text, reply_markup=kb, disable_web_page_preview=True)
    if not res:
        await safe_answer(callback.message, text, reply_markup=kb, disable_web_page_preview=True)
    await callback.answer()


@router.callback_query(F.data.startswith("plat_tab:"))
async def cb_platform_tab(callback: CallbackQuery):
    tab = callback.data.split(":", 1)[1]
    text = get_platform_guide_text(tab, settings.BOT_USERNAME)
    kb = get_platforms_keyboard(tab)
    await safe_edit(callback.message, text, reply_markup=kb, disable_web_page_preview=True)
    await callback.answer()


@router.message(F.text.in_({"📸 ابزار اینستا", "📸 استوری و هایلایت"}))
async def btn_ig_tools_hub(message: Message, state: FSMContext):
    await state.clear()
    await safe_answer(
        message,
        "📸 **ابزارهای تخصصی اینستاگرام**\n\n"
        "یکی از ابزارهای زیر را انتخاب کنید (یا مستقیم آیدی پیج مثل `natgeo` را بفرستید):",
        reply_markup=get_ig_tools_keyboard()
    )


@router.callback_query(F.data == "open_ig_tools")
async def cb_open_ig_tools(callback: CallbackQuery):
    text = (
        "📸 **ابزارهای تخصصی اینستاگرام**\n\n"
        "یکی از ابزارهای زیر را انتخاب کنید (یا مستقیم آیدی پیج مثل `natgeo` را بفرستید):"
    )
    res = await safe_edit(callback.message, text, reply_markup=get_ig_tools_keyboard())
    if not res:
        await safe_answer(callback.message, text, reply_markup=get_ig_tools_keyboard())
    await callback.answer()


@router.callback_query(F.data.startswith("ig_tool:"))
async def cb_ig_tool_action(callback: CallbackQuery, state: FSMContext):
    tool = callback.data.split(":", 1)[1]
    if tool == "story":
        if not account_pool.has_connected_account():
            await callback.answer("⚠️ بخش استوری موقتاً غیرفعال است.", show_alert=True)
            await safe_answer(callback.message, f"⚠️ **بخش استوری موقتاً غیرفعال است**\n\n{NO_ACCOUNT_STORIES_MSG}")
            return
        await state.set_state(UserDownloadFlow.waiting_for_story)
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            ikb_btn(text="❌ انصراف", callback_data="cancel_flow", style="danger")
        ]])
        await safe_answer(
            callback.message,
            "📸 **مشاهده و دانلود استوری‌های فعال (مخفیانه و بدون سین)**\n\n"
            "آیدی پیج (مثل `@username`) یا لینک استوری را بفرستید:",
            reply_markup=kb
        )
        await callback.answer()
    elif tool == "highlight":
        if not account_pool.has_connected_account():
            await callback.answer("⚠️ بخش هایلایت موقتاً غیرفعال است.", show_alert=True)
            await safe_answer(callback.message, f"⚠️ **بخش هایلایت‌ها موقتاً غیرفعال است**\n\n{NO_ACCOUNT_STORIES_MSG}")
            return
        await state.set_state("waiting_for_highlight")
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            ikb_btn(text="❌ انصراف", callback_data="cancel_flow", style="danger")
        ]])
        await safe_answer(
            callback.message,
            "🌟 **دانلود هایلایت‌های اینستاگرام**\n\n"
            "لینک هایلایت یا آیدی پیج (مثل `@username`) را بفرستید:",
            reply_markup=kb
        )
        await callback.answer()
    elif tool == "profile":
        await state.clear()
        await safe_answer(
            callback.message,
            "👤 **دانلود عکس پروفایل با کیفیت اصلی (HD)**\n\n"
            "فقط آیدی پیج (مثلاً `natgeo` یا `@natgeo`) یا لینک پروفایل را بفرستید!"
        )
        await callback.answer()
    elif tool == "monitor":
        await state.clear()
        from bot.handlers.story_monitor import _render_monitor_menu
        text, kb = await _render_monitor_menu(callback.from_user.id)
        await safe_answer(callback.message, text, reply_markup=kb)
        await callback.answer()


@router.message(F.text == "📸 مشاهده و دانلود استوری")
async def btn_download_stories(message: Message, state: FSMContext):
    if not account_pool.has_connected_account():
        await state.clear()
        await safe_answer(
            message,
            f"⚠️ **بخش استوری موقتاً غیرفعال است**\n\n{NO_ACCOUNT_STORIES_MSG}"
        )
        return
    await state.set_state(UserDownloadFlow.waiting_for_story)
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        ikb_btn(text="❌ انصراف", callback_data="cancel_flow", style="danger")
    ]])
    await safe_answer(
        message,
        "📸 **مشاهده و دانلود استوری‌های فعال (مخفیانه و بدون سین)**\n\n"
        "لطفاً آیدی پیج یا لینک استوری را ارسال کنید:\n\n"
        "نمونه‌ها:\n"
        "• `@username` یا `username`\n"
        "• `https://www.instagram.com/stories/username/`\n\n"
        "💡 ربات استوری‌های فعال این کاربر را استخراج کرده و برایتان ارسال می‌کند.",
        reply_markup=kb,
        disable_web_page_preview=True
    )


@router.message(F.text == "👤 عکس پروفایل HD")
async def btn_download_profile(message: Message, state: FSMContext):
    await state.clear()
    await safe_answer(
        message,
        "👤 **دانلود عکس پروفایل با کیفیت اصلی (HD)**\n\n"
        "لطفاً آیدی پیج یا لینک پروفایل مورد نظر را بفرستید:\n\n"
        "نمونه‌ها:\n"
        "• `natgeo` یا `@natgeo`\n"
        "• `https://www.instagram.com/natgeo/`\n\n"
        "💡 عکس پروفایل همراه با آمار پیج و اطلاعات کامل برایتان ارسال می‌شود.",
        disable_web_page_preview=True
    )


async def _build_account_view(user_id: int, user_obj=None):
    async with get_db_session() as session:
        user = user_obj or await crud.get_user_by_id(session, user_id)
        if not user:
            return None, None
        
        ref_count = await crud.sync_user_referral_quota(session, user)
        join_date_str = user.join_date.strftime("%Y/%m/%d") if user.join_date else "-"
        max_daily = crud.get_user_max_daily_quota(user, settings.DEFAULT_DAILY_QUOTA, ref_count=ref_count)

        text = get_account_message(
            user_id=user.telegram_id,
            username=user.username,
            first_name=user.first_name or "کاربر",
            daily_quota=user.daily_quota,
            max_daily=max_daily,
            referrals_count=ref_count,
            ref_reward=settings.DEFAULT_REFERRAL_REWARD,
            total_downloads=user.total_downloads,
            join_date=join_date_str
        )
        kb = get_account_menu_keyboard()
        return text, kb


@router.message(F.text.in_({"👤 حساب من", "👤 حساب من و سهمیه"}))
@router.message(Command("account"))
async def btn_my_account(message: Message, state: FSMContext = None):
    if state:
        await state.clear()
    user_id = message.from_user.id
    async with get_db_session() as session:
        user = await crud.get_user_by_id(session, user_id)
        if not user:
            user, _ = await crud.get_or_create_user(
                session=session,
                telegram_id=user_id,
                username=message.from_user.username,
                first_name=message.from_user.first_name,
                last_name=message.from_user.last_name
            )
    text, kb = await _build_account_view(user_id, user_obj=user)
    if text and kb:
        await safe_answer(message, text, reply_markup=kb)


@router.callback_query(F.data.in_({"acc_back", "acc_refresh", "acc_stats"}))
async def cb_account_back_or_refresh(callback: CallbackQuery):
    user_id = callback.from_user.id
    text, kb = await _build_account_view(user_id)
    if text and kb:
        await safe_edit(callback.message, text, reply_markup=kb)
        await callback.answer("🔄 اطلاعات حساب به‌روزرسانی شد.")


@router.callback_query(F.data == "acc_referral")
async def cb_account_referral(callback: CallbackQuery):
    user_id = callback.from_user.id
    async with get_db_session() as session:
        ref_count, _ = await crud.get_referral_stats(session, user_id)
        text = get_referral_message(
            bot_username=settings.BOT_USERNAME,
            user_id=user_id,
            reward_amount=settings.DEFAULT_REFERRAL_REWARD,
            ref_count=ref_count
        )
        kb = get_referral_keyboard(settings.BOT_USERNAME, user_id, show_back=True)
        res = await safe_edit(callback.message, text, reply_markup=kb, disable_web_page_preview=True)
        if not res:
            await safe_answer(callback.message, text, reply_markup=kb, disable_web_page_preview=True)
        await callback.answer()


@router.callback_query(F.data == "acc_history")
async def cb_account_history(callback: CallbackQuery):
    user_id = callback.from_user.id
    async with get_db_session() as session:
        downloads = await crud.get_user_download_history(session, user_id, limit=8)

    content_icons = {
        "reel": "🎬 ریلز اینستاگرام", "post": "🖼 پست اینستاگرام", "carousel": "📦 آلبوم اینستاگرام",
        "profile": "👤 عکس پروفایل", "story": "📸 استوری", "highlight": "🌟 هایلایت",
        "spotify": "🎧 آهنگ اسپاتیفای", "music": "🎵 موزیک",
        "tiktok": "🎵 تیک‌تاک", "pinterest": "📌 پینترست",
        "soundcloud": "☁️ ساندکلود", "reddit": "👽 ردیت",
        "unknown": "🔗 محتوا"
    }

    if not downloads:
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            ikb_btn(text="🔙 بازگشت به حساب کاربری", callback_data="acc_back", style="primary")
        ]])
        text = (
            "📚 **تاریخچه دانلود شما خالی است.**\n\n"
            "هنوز فایلی توسط شما دانلود نشده است. برای دانلود، کافیست لینک یکی از پلتفرم‌های پشتیبانی‌شده را بفرستید."
        )
        res = await safe_edit(callback.message, text, reply_markup=kb)
        if not res:
            await safe_answer(callback.message, text, reply_markup=kb)
        await callback.answer()
        return

    lines = ["📚 **آخرین دانلودهای شما:**\n"]
    buttons = []

    for idx, dl in enumerate(downloads, 1):
        type_name = content_icons.get(dl.content_type, "🔗 محتوا")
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

    buttons.append([
        ikb_btn(text="🔙 بازگشت به حساب کاربری", callback_data="acc_back")
    ])
    kb = InlineKeyboardMarkup(inline_keyboard=buttons)
    res = await safe_edit(callback.message, "\n".join(lines), reply_markup=kb)
    if not res:
        await safe_answer(callback.message, "\n".join(lines), reply_markup=kb)
    await callback.answer()


@router.message(F.text == "🎁 دعوت دوستان")
async def btn_invite_friends(message: Message):
    user_id = message.from_user.id
    async with get_db_session() as session:
        ref_count, _ = await crud.get_referral_stats(session, user_id)
        text = get_referral_message(
            bot_username=settings.BOT_USERNAME,
            user_id=user_id,
            reward_amount=settings.DEFAULT_REFERRAL_REWARD,
            ref_count=ref_count
        )
        kb = get_referral_keyboard(settings.BOT_USERNAME, user_id)
        await safe_answer(message, text, reply_markup=kb, disable_web_page_preview=True)


@router.callback_query(F.data == "refresh_referral")
async def cb_refresh_referral(callback: CallbackQuery):
    user_id = callback.from_user.id
    async with get_db_session() as session:
        ref_count, _ = await crud.get_referral_stats(session, user_id)
        text = get_referral_message(
            bot_username=settings.BOT_USERNAME,
            user_id=user_id,
            reward_amount=settings.DEFAULT_REFERRAL_REWARD,
            ref_count=ref_count
        )
        kb = get_referral_keyboard(settings.BOT_USERNAME, user_id)
        await safe_edit(callback.message, text, reply_markup=kb, disable_web_page_preview=True)
        await callback.answer("🔄 آمار دعوت به‌روزرسانی شد.")


@router.message(F.text == "📊 آمار من")
async def btn_my_stats(message: Message):
    user_id = message.from_user.id
    async with get_db_session() as session:
        user = await crud.get_user_by_id(session, user_id)
        if not user:
            return

        ref_count = await crud.sync_user_referral_quota(session, user)
        max_daily = crud.get_user_max_daily_quota(user, settings.DEFAULT_DAILY_QUOTA, ref_count=ref_count)
        text = get_stats_message(
            daily_quota=user.daily_quota,
            max_daily=max_daily,
            ref_count=ref_count,
            ref_reward=settings.DEFAULT_REFERRAL_REWARD,
            total_downloads=user.total_downloads
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🎁 دعوت از دوستان (افزایش سهمیه)", callback_data="acc_referral")],
            [InlineKeyboardButton(text="🔄 بروزرسانی آمار", callback_data="refresh_stats")]
        ])
        await safe_answer(message, text, reply_markup=kb)


@router.callback_query(F.data == "refresh_stats")
async def cb_refresh_stats(callback: CallbackQuery):
    user_id = callback.from_user.id
    async with get_db_session() as session:
        user = await crud.get_user_by_id(session, user_id)
        if not user:
            await callback.answer()
            return

        ref_count = await crud.sync_user_referral_quota(session, user)
        max_daily = crud.get_user_max_daily_quota(user, settings.DEFAULT_DAILY_QUOTA, ref_count=ref_count)
        text = get_stats_message(
            daily_quota=user.daily_quota,
            max_daily=max_daily,
            ref_count=ref_count,
            ref_reward=settings.DEFAULT_REFERRAL_REWARD,
            total_downloads=user.total_downloads
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🎁 دعوت از دوستان (افزایش سهمیه)", callback_data="acc_referral")],
            [InlineKeyboardButton(text="🔄 بروزرسانی آمار", callback_data="refresh_stats")]
        ])
        await safe_edit(callback.message, text, reply_markup=kb)
        await callback.answer("🔄 آمار به‌روز شد.")


@router.callback_query(F.data == "show_referral_from_btn")
async def cb_show_referral_from_btn(callback: CallbackQuery):
    return await cb_account_referral(callback)


@router.message(F.text == "❓ راهنما")
@router.message(Command("help"))
async def btn_help(message: Message, state: FSMContext = None):
    if state:
        await state.clear()
    await safe_answer(
        message,
        get_help_message(settings.BOT_USERNAME),
        reply_markup=get_help_inline_keyboard(),
        disable_web_page_preview=True
    )


@router.callback_query(F.data == "open_help")
async def cb_open_help(callback: CallbackQuery):
    text = get_help_message(settings.BOT_USERNAME)
    kb = get_help_inline_keyboard()
    res = await safe_edit(callback.message, text, reply_markup=kb, disable_web_page_preview=True)
    if not res:
        await safe_answer(callback.message, text, reply_markup=kb, disable_web_page_preview=True)
    await callback.answer()




@router.callback_query(F.data == "check_force_join")
async def cb_check_force_join(callback: CallbackQuery, bot: Bot, state: FSMContext = None):
    user_id = callback.from_user.id
    from bot.middlewares.force_join import get_unjoined_channels
    unjoined = await get_unjoined_channels(bot, user_id)
    if unjoined:
        await callback.answer("⚠️ هنوز در کانال عضو نشده‌اید! لطفاً ابتدا عضو شوید و سپس دکمه را بزنید.", show_alert=True)
        return

    await callback.answer("✅ عضویت شما با موفقیت تایید شد!", show_alert=True)

    pending_url = None
    if state:
        state_data = await state.get_data()
        pending_url = state_data.get("pending_download_url")
        if pending_url:
            await state.update_data(pending_download_url=None)

    if pending_url:
        from bot.downloader.extractor import parse_supported_url
        from bot.handlers.download import enqueue_download_url
        content_type, shortcode = parse_supported_url(pending_url)
        if callback.message:
            try:
                await callback.message.edit_text("✅ **عضویت شما تایید شد!**\n\n⏳ در حال شروع و آماده‌سازی دانلود لینک شما...", parse_mode="Markdown")
            except Exception:
                pass
        await enqueue_download_url(
            bot=bot,
            user_id=user_id,
            chat_id=callback.message.chat.id,
            url=pending_url,
            content_type=content_type,
            shortcode=shortcode,
            is_group=False
        )
    else:
        if callback.message:
            try:
                await callback.message.edit_text(
                    "✅ **عضویت شما با موفقیت تایید شد!**\n\n"
                    "اکنون می‌توانید لینک هر پست، ریلز، ویدیو یا آهنگ از اینستاگرام، تیک‌تاک، اسپاتیفای، پینترست، ساندکلود یا ردیت را بفرستید تا فوراً دانلود شود. 🚀",
                    parse_mode="Markdown"
                )
            except Exception:
                pass


