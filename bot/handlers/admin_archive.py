import logging
import re
from aiogram import Router, F, Bot
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery, Message, InlineKeyboardMarkup,
    ReplyKeyboardMarkup, KeyboardButton, KeyboardButtonRequestChat,
    ChatAdministratorRights,
)

from bot.config import settings
from bot.database import crud
from bot.database.session import get_db_session
from bot.services.archive import (
    KEY_ENABLED, KEY_INCLUDE_STORIES,
    get_archive_config, set_archive_channel,
    toggle_archive_setting, verify_channel_access,
    get_telegram_api_config, save_telegram_api_setting,
    mask_secret, test_local_bot_api_url,
)
from bot.utils.keyboards import get_admin_reply_keyboard, ikb_btn
from bot.utils.telegram_helpers import safe_answer, safe_edit

logger = logging.getLogger(__name__)
router = Router(name="admin_archive_router")

REQ_PRIMARY_ID = 701
REQ_BACKUP_ID = 702


class ArchiveChannelState(StatesGroup):
    waiting_primary = State()
    waiting_backup = State()
    waiting_api_id = State()
    waiting_api_hash = State()
    waiting_local_api_url = State()


def _is_admin_filter(event) -> bool:
    return event.from_user is not None and settings.is_admin(event.from_user.id)


router.message.filter(_is_admin_filter)
router.callback_query.filter(_is_admin_filter)


def _channel_picker_keyboard(slot: str) -> ReplyKeyboardMarkup:
    req_id = REQ_PRIMARY_ID if slot == "primary" else REQ_BACKUP_ID
    label = "📢 انتخاب کانال اصلی از لیست تلگرام" if slot == "primary" else "🛡 انتخاب کانال پشتیبانی از لیست تلگرام"
    admin_rights = ChatAdministratorRights(
        is_anonymous=False,
        can_manage_chat=True,
        can_delete_messages=False,
        can_manage_video_chats=False,
        can_restrict_members=False,
        can_promote_members=False,
        can_change_info=False,
        can_invite_users=False,
        can_post_messages=True,
        can_edit_messages=False,
        can_pin_messages=False,
    )
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(
                    text=label,
                    request_chat=KeyboardButtonRequestChat(
                        request_id=req_id,
                        chat_is_channel=True,
                        user_administrator_rights=admin_rights,
                        bot_administrator_rights=admin_rights,
                        request_title=True,
                    )
                )
            ],
            [KeyboardButton(text="❌ انصراف از انتخاب کانال")],
        ],
        resize_keyboard=True,
        one_time_keyboard=True,
    )


async def _render_archive_panel() -> tuple[str, InlineKeyboardMarkup]:
    cfg = await get_archive_config()
    async with get_db_session() as session:
        stats = await crud.get_archive_stats(session)

    size_mb = stats["total_bytes"] / (1024 * 1024)
    size_str = f"{size_mb:.1f} MB" if size_mb < 1024 else f"{size_mb / 1024:.2f} GB"

    p_line = f"🟢 **{cfg['primary_title'] or 'کانال اصلی'}** (`{cfg['primary_id']}`)" if cfg["primary_id"] else "⚪ تنظیم نشده"
    b_line = f"🟢 **{cfg['backup_title'] or 'کانال پشتیبانی'}** (`{cfg['backup_id']}`)" if cfg["backup_id"] else "⚪ تنظیم نشده"
    api_line = "🟢 فعال (سقف آپلود تا ۲ گیگابایت)" if settings.LOCAL_BOT_API_URL else "🟡 استاندارد (فشرده‌سازی خودکار بالای ۵۰MB)"

    text = (
        "🗄 **مدیریت کانال‌های آرشیو دائمی**\n\n"
        f"1️⃣ **کانال اصلی (Primary):**\n└ {p_line}\n\n"
        f"2️⃣ **کانال پشتیبانی (Backup):**\n└ {b_line}\n\n"
        f"📦 **محتوای آرشیوشده:** **{stats['count']} فایل** ({size_str})\n"
        f"🚀 **وضعیت سقف ۵۰ مگ:** {api_line}\n\n"
        f"• **آرشیو خودکار:** {'🟢 روشن' if cfg['enabled'] else '🔴 خاموش'}\n"
        f"• **ذخیره استوری و هایلایت:** {'🟢 روشن' if cfg['include_stories'] else '🔴 خاموش (پیشنهادی)'}\n\n"
        "💡 *فایل‌ها فقط یک‌بار آپلود می‌شوند؛ کانال پشتیبانی بدون مصرف ترافیک اضافه کپی می‌شود!*"
    )

    rows = [
        [
            ikb_btn(
                text="✏️ تغییر کانال اصلی" if cfg["primary_id"] else "➕ انتخاب کانال اصلی",
                callback_data="arch_pick:primary",
                style="primary",
            ),
            ikb_btn(
                text="✏️ تغییر کانال پشتیبانی" if cfg["backup_id"] else "➕ انتخاب کانال پشتیبانی",
                callback_data="arch_pick:backup",
                style="primary",
            ),
        ],
    ]
    rm_row = []
    if cfg["primary_id"]:
        rm_row.append(ikb_btn("🧪 تست اصلی", callback_data="arch_test:primary"))
        rm_row.append(ikb_btn("🗑 حذف اصلی", callback_data="arch_clear:primary", style="danger"))
    if rm_row:
        rows.append(rm_row)

    rm_row2 = []
    if cfg["backup_id"]:
        rm_row2.append(ikb_btn("🧪 تست پشتیبانی", callback_data="arch_test:backup"))
        rm_row2.append(ikb_btn("🗑 حذف پشتیبانی", callback_data="arch_clear:backup", style="danger"))
    if rm_row2:
        rows.append(rm_row2)

    rows.extend([
        [
            ikb_btn(
                f"آرشیو خودکار: {'🟢 روشن' if cfg['enabled'] else '🔴 خاموش'}",
                callback_data="arch_toggle:enabled",
                style="success" if cfg["enabled"] else "danger",
            )
        ],
        [
            ikb_btn(
                f"استوری/هایلایت: {'🟢 روشن' if cfg['include_stories'] else '🔴 خاموش'}",
                callback_data="arch_toggle:stories",
            )
        ],
        [
            ikb_btn("🚀 تنظیم API و سقف ۲ گیگ", callback_data="arch_2gb_info", style="primary"),
            ikb_btn("🔙 منوی ادمین", callback_data="admin_menu"),
        ],
    ])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data == "admin_archive")
async def cb_admin_archive(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    text, kb = await _render_archive_panel()
    await safe_edit(callback.message, text, reply_markup=kb)
    await callback.answer()


@router.callback_query(F.data.startswith("arch_toggle:"))
async def cb_arch_toggle(callback: CallbackQuery):
    which = callback.data.split(":", 1)[1]
    if which == "enabled":
        new_val = await toggle_archive_setting(KEY_ENABLED, default=True)
        await callback.answer(f"آرشیو خودکار {'روشن ✅' if new_val else 'خاموش ⛔'} شد.")
    elif which == "stories":
        new_val = await toggle_archive_setting(KEY_INCLUDE_STORIES, default=False)
        await callback.answer(f"آرشیو استوری/هایلایت {'روشن ✅' if new_val else 'خاموش ⛔'} شد.")
    text, kb = await _render_archive_panel()
    await safe_edit(callback.message, text, reply_markup=kb)


@router.callback_query(F.data.startswith("arch_clear:"))
async def cb_arch_clear(callback: CallbackQuery):
    slot = callback.data.split(":", 1)[1]
    if slot not in ("primary", "backup"):
        await callback.answer()
        return
    await set_archive_channel(slot, None, "")
    await callback.answer("🗑 کانال از تنظیمات حذف شد.", show_alert=True)
    text, kb = await _render_archive_panel()
    await safe_edit(callback.message, text, reply_markup=kb)


@router.callback_query(F.data.startswith("arch_test:"))
async def cb_arch_test(callback: CallbackQuery, bot: Bot):
    slot = callback.data.split(":", 1)[1]
    cfg = await get_archive_config()
    chat_id = cfg["primary_id"] if slot == "primary" else cfg["backup_id"]
    if not chat_id:
        await callback.answer("این کانال هنوز تنظیم نشده.", show_alert=True)
        return
    ok, title, msg = await verify_channel_access(bot, chat_id)
    await callback.answer(f"{'✅' if ok else '❌'} {title}: {msg}"[:190], show_alert=True)


async def _render_api_2gb_panel() -> tuple[str, InlineKeyboardMarkup]:
    cfg = await get_telegram_api_config()
    api_id_str = f"🟢 `{cfg['api_id']}`" if cfg["api_id"] else "⚪ تنظیم نشده"
    api_hash_str = f"🟢 `{mask_secret(cfg['api_hash'])}`" if cfg["api_hash"] else "⚪ تنظیم نشده"
    local_url_str = f"🟢 `{cfg['local_api_url']}`" if cfg["local_api_url"] else "🟡 خاموش (فشرده‌سازی خودکار بالای ۵۰MB فعال است)"

    text = (
        "🚀 **تنظیمات API تلگرام و سقف ۲ گیگابایت**\n\n"
        f"• **API_ID:** {api_id_str}\n"
        f"• **API_HASH:** {api_hash_str}\n"
        f"• **Local Bot API URL:** {local_url_str}\n\n"
        "💡 *مقادیر `API_ID` و `API_HASH` رایگان از `https://my.telegram.org` دریافت می‌شوند و پس از ثبت همینجا، "
        "خودکار در دیتابیس و فایل `.env` ذخیره می‌شوند (پیام حاوی `API_HASH` هم بلافاصله برای امنیت پاک می‌شود).*\n\n"
        "📌 *برای فعال‌سازی کامل سقف ۲ گیگابایت، پس از ثبت `API_ID` و `API_HASH` سرویس `local-api` را اجرا و آدرس آن را وارد و ری‌استارت کنید:*\n"
        "`docker compose --profile local-api up -d --build`"
    )

    rows = [
        [
            ikb_btn("✏️ تغییر API_ID" if cfg["api_id"] else "➕ ثبت API_ID", callback_data="api_set:id", style="primary"),
            ikb_btn("✏️ تغییر API_HASH" if cfg["api_hash"] else "➕ ثبت API_HASH", callback_data="api_set:hash", style="primary"),
        ],
        [
            ikb_btn(
                "✏️ تغییر Local API URL" if cfg["local_api_url"] else "➕ ثبت Local API URL",
                callback_data="api_set:url",
                style="success" if cfg["local_api_url"] else None,
            ),
        ],
    ]
    util_row = []
    if cfg["local_api_url"]:
        util_row.append(ikb_btn("🧪 تست اتصال", callback_data="api_test_local"))
        util_row.append(ikb_btn("🗑 حذف URL", callback_data="api_clear:url", style="danger"))
    if util_row:
        rows.append(util_row)

    if cfg["api_id"] or cfg["api_hash"]:
        rows.append([
            ikb_btn("🗑 پاک کردن API_ID و API_HASH", callback_data="api_clear:creds", style="danger"),
        ])

    rows.append([
        ikb_btn("🔙 بازگشت به کانال‌های آرشیو", callback_data="admin_archive"),
    ])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data == "arch_2gb_info")
async def cb_arch_2gb_info(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    text, kb = await _render_api_2gb_panel()
    await safe_edit(callback.message, text, reply_markup=kb)
    await callback.answer()


@router.callback_query(F.data.startswith("api_set:"))
async def cb_api_set_prompt(callback: CallbackQuery, state: FSMContext):
    target = callback.data.split(":", 1)[1]
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        ikb_btn("❌ انصراف", callback_data="arch_2gb_info", style="danger")
    ]])
    if target == "id":
        await state.set_state(ArchiveChannelState.waiting_api_id)
        await safe_edit(
            callback.message,
            "🔢 **ثبت `TELEGRAM_API_ID`**\n\n"
            "عدد `App api_id` دریافتی از `my.telegram.org` را همینجا ارسال کنید:\n*(مثال: `12345678`)*",
            reply_markup=kb,
        )
    elif target == "hash":
        await state.set_state(ArchiveChannelState.waiting_api_hash)
        await safe_edit(
            callback.message,
            "🔑 **ثبت `TELEGRAM_API_HASH`**\n\n"
            "رشته ۳۲ کاراکتری `App api_hash` دریافتی از `my.telegram.org` را ارسال کنید:\n"
            "🛡 *برای امنیت، پیام شما بلافاصله پس از ذخیره از چت حذف می‌شود.*",
            reply_markup=kb,
        )
    elif target == "url":
        await state.set_state(ArchiveChannelState.waiting_local_api_url)
        await safe_edit(
            callback.message,
            "🌐 **ثبت `LOCAL_BOT_API_URL`**\n\n"
            "آدرس سرور Local Bot API را ارسال کنید:\n"
            "• داکر: `http://telegram-bot-api:8081`\n"
            "• لوکال سرور: `http://127.0.0.1:8081`",
            reply_markup=kb,
        )
    await callback.answer()


@router.callback_query(F.data.startswith("api_clear:"))
async def cb_api_clear(callback: CallbackQuery):
    target = callback.data.split(":", 1)[1]
    if target == "url":
        await save_telegram_api_setting("LOCAL_BOT_API_URL", "")
        await callback.answer("🗑 آدرس Local API حذف شد (پس از ری‌استارت اعمال می‌شود).", show_alert=True)
    elif target == "creds":
        await save_telegram_api_setting("TELEGRAM_API_ID", "")
        await save_telegram_api_setting("TELEGRAM_API_HASH", "")
        await callback.answer("🗑 API_ID و API_HASH پاک شدند.", show_alert=True)
    text, kb = await _render_api_2gb_panel()
    await safe_edit(callback.message, text, reply_markup=kb)


@router.callback_query(F.data == "api_test_local")
async def cb_api_test_local(callback: CallbackQuery):
    cfg = await get_telegram_api_config()
    if not cfg["local_api_url"]:
        await callback.answer("ابتدا Local API URL را ثبت کنید.", show_alert=True)
        return
    ok, msg = await test_local_bot_api_url(cfg["local_api_url"], settings.BOT_TOKEN)
    await callback.answer(f"{'✅' if ok else '❌'} {msg}"[:190], show_alert=True)


@router.message(ArchiveChannelState.waiting_api_id, F.text)
async def handle_api_id_input(message: Message, state: FSMContext):
    val = (message.text or "").strip()
    if val == "/cancel":
        await state.clear()
        text, kb = await _render_api_2gb_panel()
        await safe_answer(message, text, reply_markup=kb)
        return
    if not val.isdigit() or not (4 <= len(val) <= 12):
        await safe_answer(message, "⚠️ `API_ID` باید فقط عدد باشد (۴ تا ۱۲ رقم). لطفاً دوباره ارسال کنید یا `/cancel` بزنید.")
        return
    await save_telegram_api_setting("TELEGRAM_API_ID", val)
    await state.clear()
    try:
        await message.delete()
    except Exception:
        pass
    text, kb = await _render_api_2gb_panel()
    await safe_answer(message, f"✅ **API_ID با موفقیت ذخیره شد.**\n\n{text}", reply_markup=kb)


@router.message(ArchiveChannelState.waiting_api_hash, F.text)
async def handle_api_hash_input(message: Message, state: FSMContext):
    val = (message.text or "").strip().lower()
    if val == "/cancel":
        await state.clear()
        text, kb = await _render_api_2gb_panel()
        await safe_answer(message, text, reply_markup=kb)
        return
    if not re.fullmatch(r"[0-9a-f]{32}", val):
        await safe_answer(message, "⚠️ `API_HASH` باید یک رشته ۳۲ کاراکتری (شامل اعداد و حروف `a-f`) باشد. دوباره ارسال کنید یا `/cancel` بزنید.")
        return
    await save_telegram_api_setting("TELEGRAM_API_HASH", val)
    await state.clear()
    # Immediately remove sensitive hash message from Telegram chat history!
    try:
        await message.delete()
    except Exception:
        pass
    text, kb = await _render_api_2gb_panel()
    await safe_answer(message, f"✅ **API_HASH با موفقیت ذخیره و پیام شما حذف شد.**\n\n{text}", reply_markup=kb)


@router.message(ArchiveChannelState.waiting_local_api_url, F.text)
async def handle_local_api_url_input(message: Message, state: FSMContext):
    val = (message.text or "").strip().rstrip("/")
    if val == "/cancel":
        await state.clear()
        text, kb = await _render_api_2gb_panel()
        await safe_answer(message, text, reply_markup=kb)
        return
    if not re.match(r"^https?://[^\s/]+(?::\d+)?(?:/[^\s]*)?$", val, re.IGNORECASE):
        await safe_answer(message, "⚠️ فرمت آدرس معتبر نیست. مثال: `http://127.0.0.1:8081` یا `http://telegram-bot-api:8081`")
        return

    ok, test_msg = await test_local_bot_api_url(val, settings.BOT_TOKEN)
    await save_telegram_api_setting("LOCAL_BOT_API_URL", val)
    await state.clear()
    note = (
        f"✅ **آدرس ذخیره شد و اتصال برقرار است!**\n_{test_msg}_\n🔄 برای فعال‌سازی روی ربات، یک‌بار ربات را **ری‌استارت** کنید."
        if ok else
        f"⚠️ **آدرس ذخیره شد، اما فعلاً در دسترس نیست:**\n_{test_msg}_\n💡 پس از راه‌اندازی سرور Local Bot API، دکمه **تست اتصال** را بزنید و ربات را ری‌استارت کنید."
    )
    text, kb = await _render_api_2gb_panel()
    await safe_answer(message, f"{note}\n\n{text}", reply_markup=kb)


@router.callback_query(F.data.startswith("arch_pick:"))
async def cb_arch_pick(callback: CallbackQuery, state: FSMContext):
    slot = callback.data.split(":", 1)[1]
    if slot not in ("primary", "backup"):
        await callback.answer()
        return
    await state.set_state(ArchiveChannelState.waiting_primary if slot == "primary" else ArchiveChannelState.waiting_backup)
    slot_label = "کانال اصلی (Primary)" if slot == "primary" else "کانال پشتیبانی (Backup)"
    await safe_answer(
        callback.message,
        f"📡 **انتخاب {slot_label}**\n\n"
        "کافیست یکی از ۳ روش ساده زیر را انجام دهید:\n"
        "1️⃣ دکمه **انتخاب کانال از لیست تلگرام** در کیبورد پایین را بزنید *(ساده‌ترین)*\n"
        "2️⃣ یک پیام از کانال خصوصی مورد نظر را همینجا **فوروارد** کنید\n"
        "3️⃣ آیدی عددی (`-100...`) یا `@username` کانال را ارسال کنید\n\n"
        "⚠️ مطمئن شوید ربات در آن کانال **ادمین با دسترسی ارسال پیام** است (و کانال **خصوصی** باشد).",
        reply_markup=_channel_picker_keyboard(slot),
    )
    await callback.answer()


@router.message(ArchiveChannelState.waiting_primary, F.text == "❌ انصراف از انتخاب کانال")
@router.message(ArchiveChannelState.waiting_backup, F.text == "❌ انصراف از انتخاب کانال")
async def cancel_archive_pick(message: Message, state: FSMContext):
    await state.clear()
    await safe_answer(message, "✅ انتخاب کانال لغو شد.", reply_markup=get_admin_reply_keyboard())
    text, kb = await _render_archive_panel()
    await safe_answer(message, text, reply_markup=kb)


@router.message(ArchiveChannelState.waiting_primary)
@router.message(ArchiveChannelState.waiting_backup)
async def handle_archive_channel_input(message: Message, state: FSMContext, bot: Bot):
    curr = await state.get_state()
    slot = "primary" if curr == ArchiveChannelState.waiting_primary.state else "backup"
    slot_label = "کانال اصلی" if slot == "primary" else "کانال پشتیبانی"

    chat_id = None
    # Method 1: Native Telegram Chat Picker button (chat_shared)
    if message.chat_shared:
        chat_id = message.chat_shared.chat_id
    # Method 2: Forwarded message from the private channel
    elif message.forward_origin and getattr(message.forward_origin, "chat", None):
        chat_id = message.forward_origin.chat.id
    elif getattr(message, "forward_from_chat", None):
        chat_id = message.forward_from_chat.id
    # Method 3: Numeric chat ID (-100...) or @username
    elif message.text:
        raw = message.text.strip()
        if raw.lstrip("-").isdigit():
            chat_id = int(raw)
        elif raw.startswith("@") and len(raw) >= 4:
            try:
                ch = await bot.get_chat(raw)
                chat_id = ch.id
            except Exception:
                chat_id = None

    if not chat_id:
        await safe_answer(
            message,
            "⚠️ کانال شناسایی نشد. لطفاً با دکمه پایین کانال را انتخاب کنید، یک پیام از آن فوروارد کنید یا آیدی `-100...` آن را بفرستید.",
            reply_markup=_channel_picker_keyboard(slot),
        )
        return

    ok, title, status_msg = await verify_channel_access(bot, chat_id)
    if not ok:
        await safe_answer(
            message,
            f"❌ **{status_msg}**\n\nلطفاً مجوز ربات را بررسی کنید و دوباره تلاش کنید.",
            reply_markup=_channel_picker_keyboard(slot),
        )
        return

    await set_archive_channel(slot, chat_id, title)
    await state.clear()
    await safe_answer(
        message,
        f"✅ **{slot_label} با موفقیت ثبت شد!**\n\n"
        f"📢 نام: **{title}**\n"
        f"🆔 شناسه: `{chat_id}`\n"
        f"🧪 وضعیت: {status_msg}",
        reply_markup=get_admin_reply_keyboard(),
    )
    text, kb = await _render_archive_panel()
    await safe_answer(message, text, reply_markup=kb)
