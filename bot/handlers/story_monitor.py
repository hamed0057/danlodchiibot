import re
from typing import Union
from aiogram import Router, F
from aiogram.filters import Command
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup

from bot.config import settings
from bot.database.session import get_db_session
from bot.database import crud
from bot.downloader.extractor import extract_instagram_url, parse_instagram_url, USERNAME_REGEX
from bot.downloader.account_pool import account_pool
from bot.downloader.instagram import NO_ACCOUNT_STORIES_MSG
from bot.utils.messages import get_quota_exceeded_message
from bot.utils.keyboards import get_quota_exceeded_keyboard, ikb_btn
from bot.utils.telegram_helpers import safe_answer, safe_edit, safe_md

router = Router(name="story_monitor_router")

class StoryMonitorState(StatesGroup):
    waiting_for_username = State()


def _clean_username(text: str) -> str:
    cleaned = text.strip()
    url = extract_instagram_url(cleaned)
    if url:
        ctype, shortcode = parse_instagram_url(url)
        if shortcode:
            return shortcode.lower().strip().lstrip('@')
    return cleaned.lower().strip().lstrip('@')


async def _render_monitor_menu(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    async with get_db_session() as session:
        monitors = await crud.get_user_active_monitors(session, user_id)
        dyn = await crud.get_dynamic_story_settings(session)

    cost = dyn["story_monitor_quota_cost"]
    max_monitors = dyn["max_monitored_profiles_per_user"]
    current_count = len(monitors)

    lines = [
        "👀 **استوریچک (خبردار شدن از استوری جدید)**\n",
        "آیدی هر پیجی که دوست داری رو ثبت کن تا به محض اینکه استوری جدید گذاشت، ربات برات بفرسته! 🚀\n",
    ]
    if not account_pool.has_connected_account():
        lines.append("⚠️ *توجه: سرویس استوریچک به دلیل عدم اتصال اکانت اینستاگرام روی سرور، موقتاً غیرفعال است.*\n")
    lines.extend([
        f"💎 مصرف سهمیه برای هر پیج: **{cost} سهمیه**",
        f"📌 پیج‌های ثبت‌شده شما: **{current_count} از {max_monitors} پیج**\n",
        "📋 **لیست پیج‌های انتخابی شما:**"
    ])

    buttons = []
    if not monitors:
        lines.append("• هنوز پیجی ثبت نکرده‌اید.")
    else:
        for idx, m in enumerate(monitors, 1):
            target = m.target_username
            lines.append(f"{idx}. @{target}")
            buttons.append([
                ikb_btn(
                    text=f"❌ حذف @{target}",
                    callback_data=f"unmonitor:{target}",
                    style="danger"
                )
            ])

    if current_count < max_monitors:
        buttons.append([
            ikb_btn(text="➕ ثبت پیج جدید", callback_data="add_monitor_prompt", style="success")
        ])

    buttons.append([
        ikb_btn(text="🔄 بروزرسانی", callback_data="refresh_monitors", style="primary")
    ])

    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=buttons)


@router.message(F.text.in_({"👀 استوریچک", "👀 استوری‌چک", "🔔 مانیتور استوری"}))
@router.message(Command("monitor", "storycheck"))
async def cmd_story_monitor(message: Message, state: FSMContext):
    await state.clear()
    text, kb = await _render_monitor_menu(message.from_user.id)
    await safe_answer(message, text, reply_markup=kb)


@router.callback_query(F.data == "refresh_monitors")
async def cb_refresh_monitors(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    text, kb = await _render_monitor_menu(callback.from_user.id)
    try:
        await safe_edit(callback.message, text, reply_markup=kb)
        await callback.answer("🔄 لیست به‌روز شد.")
    except Exception:
        await callback.answer()


@router.callback_query(F.data == "add_monitor_prompt")
async def cb_add_monitor_prompt(callback: CallbackQuery, state: FSMContext):
    user_id = callback.from_user.id
    async with get_db_session() as session:
        monitors = await crud.get_user_active_monitors(session, user_id)
        dyn = await crud.get_dynamic_story_settings(session)

    if len(monitors) >= dyn["max_monitored_profiles_per_user"]:
        await callback.answer(
            f"⚠️ سقف مجاز شما ({dyn['max_monitored_profiles_per_user']} پیج) پر است.",
            show_alert=True
        )
        return

    await state.set_state(StoryMonitorState.waiting_for_username)
    cost = dyn["story_monitor_quota_cost"]
    text = (
        "➕ **ثبت پیج جدید در استوریچک**\n\n"
        f"💎 هزینه ثبت: **{cost} سهمیه**\n\n"
        "آیدی پیج اینستاگرام مورد نظرت رو بفرست:\n"
        "(مثال: `@username` یا `username`)"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="❌ انصراف", callback_data="refresh_monitors")
    ]])
    await safe_edit(callback.message, text, reply_markup=kb)


@router.message(StoryMonitorState.waiting_for_username, F.text)
async def process_monitor_target_input(message: Message, state: FSMContext):
    target = _clean_username(message.text)
    if not target or not USERNAME_REGEX.match(target):
        await message.answer("⚠️ نام کاربری یا لینک وارد شده معتبر نیست. لطفاً مجدداً ارسال فرمایید:")
        return

    await state.clear()
    await _execute_add_monitor(message, message.from_user.id, target)


@router.callback_query(F.data.startswith("monitor_page:"))
async def cb_monitor_page_direct(callback: CallbackQuery, state: FSMContext):
    """Triggered directly from button under profile picture or story."""
    target = callback.data.split(":", 1)[1].strip().lstrip('@').lower()
    await callback.answer()
    await _execute_add_monitor(callback, callback.from_user.id, target)


async def _execute_add_monitor(event: Union[Message, CallbackQuery], user_id: int, target: str):
    # Check connected account availability BEFORE consuming user quota!
    if not account_pool.has_connected_account():
        err = f"⚠️ **سرویس استوریچک موقتاً غیرفعال است**\n\n{NO_ACCOUNT_STORIES_MSG}"
        if isinstance(event, CallbackQuery):
            await safe_answer(event.message, err)
        else:
            await safe_answer(event, err)
        return

    async with get_db_session() as session:
        dyn = await crud.get_dynamic_story_settings(session)
        cost = dyn["story_monitor_quota_cost"]
        max_allowed = dyn["max_monitored_profiles_per_user"]

        # Check existing monitors
        existing_monitors = await crud.get_user_active_monitors(session, user_id)
        if len(existing_monitors) >= max_allowed:
            err = (
                "⚠️ **ظرفیت پیج‌های شما پر است!**\n\n"
                f"شما در حال حاضر {len(existing_monitors)} پیج در استوریچک دارید که سقف مجاز است.\n"
                "برای ثبت پیج جدید، ابتدا از منوی 👀 استوریچک، یکی از پیج‌ها را حذف کنید."
            )
            if isinstance(event, CallbackQuery):
                await safe_answer(event.message, err)
            else:
                await safe_answer(event, err)
            return

        # Check if already monitored
        already = any(m.target_username.lower() == target.lower() for m in existing_monitors)
        if already:
            msg = f"ℹ️ پیج **@{safe_md(target)}** از قبل در لیست استوریچک شما ثبت شده است."
            if isinstance(event, CallbackQuery):
                await safe_answer(event.message, msg)
            else:
                await safe_answer(event, msg)
            return

        # Check and consume quota
        has_quota = await crud.consume_download_quota(
            session=session,
            telegram_id=user_id,
            amount=cost,
            default_daily=settings.DEFAULT_DAILY_QUOTA
        )
        if not has_quota:
            quota_msg = get_quota_exceeded_message(
                bot_username=settings.BOT_USERNAME,
                user_id=user_id,
                reward_amount=settings.DEFAULT_REFERRAL_REWARD
            )
            warning = (
                "⚠️ **سهمیه کافی ندارید!**\n\n"
                f"ثبت هر پیج در استوریچک به **{cost} سهمیه** نیاز دارد.\n\n"
                + quota_msg
            )
            quota_kb = get_quota_exceeded_keyboard(settings.BOT_USERNAME, user_id)
            if isinstance(event, CallbackQuery):
                await safe_answer(event.message, warning, reply_markup=quota_kb)
            else:
                await safe_answer(event, warning, reply_markup=quota_kb)
            return

        # Fetch currently active story IDs to establish immediate baseline
        initial_story_ids = []
        try:
            from bot.downloader.instagram import InstagramDownloader
            dl = InstagramDownloader()
            initial_story_ids = await dl.get_user_active_story_ids(target)
        except Exception:
            pass

        # Add record to DB with baseline
        await crud.add_story_monitor(session, user_id, target, initial_story_ids=initial_story_ids)

    success_msg = (
        f"✅ **پیج @{safe_md(target)} با موفقیت در استوریچک ثبت شد!**\n\n"
        "به محض اینکه این پیج استوری جدیدی بذاره، ربات برات ارسال می‌کنه. 🚀\n"
        f"💎 {cost} سهمیه از حسابت کسر شد."
    )
    if isinstance(event, CallbackQuery):
        await safe_answer(event.message, success_msg)
    else:
        await safe_answer(event, success_msg)


@router.callback_query(F.data.startswith("unmonitor:"))
async def cb_unmonitor(callback: CallbackQuery):
    target = callback.data.split(":", 1)[1].strip().lstrip('@').lower()
    user_id = callback.from_user.id
    async with get_db_session() as session:
        removed = await crud.remove_story_monitor(session, user_id, target)

    if removed:
        await callback.answer(f"✅ پیج @{target} از استوریچک حذف شد.", show_alert=True)
    else:
        await callback.answer("این پیج در لیست شما نبود.", show_alert=True)

    text, kb = await _render_monitor_menu(user_id)
    await safe_edit(callback.message, text, reply_markup=kb)

