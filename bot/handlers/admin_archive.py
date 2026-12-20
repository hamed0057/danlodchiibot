import logging
import re
from aiogram import Router, F, Bot
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery, Message, InlineKeyboardMarkup,
    ReplyKeyboardMarkup, KeyboardButton, KeyboardButtonRequestChat,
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
    is_auto_compress_enabled, toggle_auto_compress,
    is_channel_in_cooldown, _clean_chat_id_text,
)
from bot.services.mtproto_uploader import mtproto_uploader, is_telethon_installed
from bot.utils.keyboards import get_admin_reply_keyboard, ikb_btn
from bot.utils.telegram_helpers import safe_answer, safe_edit, safe_md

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
    """Optional Telegram channel picker with NO overly strict rights flags so channels are never hidden."""
    req_id = REQ_PRIMARY_ID if slot == "primary" else REQ_BACKUP_ID
    label = "📢 انتخاب کانال اصلی (اختیاری)" if slot == "primary" else "🛡 انتخاب کانال پشتیبانی (اختیاری)"
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(
                    text=label,
                    request_chat=KeyboardButtonRequestChat(
                        request_id=req_id,
                        chat_is_channel=True,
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
    auto_comp = await is_auto_compress_enabled()
    async with get_db_session() as session:
        stats = await crud.get_archive_stats(session)

    size_mb = stats["total_bytes"] / (1024 * 1024)
    size_str = f"{size_mb:.1f} MB" if size_mb < 1024 else f"{size_mb / 1024:.2f} GB"

    if cfg["primary_id"]:
        p_icon = "🟡" if is_channel_in_cooldown(cfg["primary_id"]) else "🟢"
        p_note = " *(موقتاً خارج از دسترس)*" if is_channel_in_cooldown(cfg["primary_id"]) else ""
        p_line = f"{p_icon} **{safe_md(cfg['primary_title'] or 'کانال اصلی')}** (`{cfg['primary_id']}`){p_note}"
    else:
        p_line = "⚪ تنظیم نشده"

    if cfg["backup_id"]:
        b_icon = "🟡" if is_channel_in_cooldown(cfg["backup_id"]) else "🟢"
        b_note = " *(موقتاً خارج از دسترس)*" if is_channel_in_cooldown(cfg["backup_id"]) else ""
        b_line = f"{b_icon} **{safe_md(cfg['backup_title'] or 'کانال پشتیبانی')}** (`{cfg['backup_id']}`){b_note}"
    else:
        b_line = "⚪ تنظیم نشده"
    if settings.LOCAL_BOT_API_URL:
        api_line = "🟢 Local Bot API فعال (تا ۲ گیگ)"
    elif await mtproto_uploader.is_ready():
        api_line = "🟢 MTProto فعال (تا ۲ گیگ بدون داکر!)"
    elif auto_comp:
        api_line = "🟡 استاندارد (فشرده‌سازی خودکار بالای ۵۰MB روشن)"
    else:
        api_line = "⚪ استاندارد (فشرده‌سازی خودکار خاموش)"

    text = (
        "🗄 **مدیریت کانال‌های آرشیو دائمی**\n\n"
        f"1️⃣ **کانال اصلی (Primary):**\n└ {p_line}\n\n"
        f"2️⃣ **کانال پشتیبانی (Backup):**\n└ {b_line}\n\n"
        f"📦 **محتوای آرشیوشده:** **{stats['count']} فایل** ({size_str})\n"
        f"🚀 **محدودیت حجم:** {api_line}\n\n"
        f"• **آرشیو خودکار:** {'🟢 روشن' if cfg['enabled'] else '🔴 خاموش'}\n"
        f"• **ذخیره استوری و هایلایت:** {'🟢 روشن' if cfg['include_stories'] else '🔴 خاموش (پیشنهادی)'}\n\n"
        "💡 *فایل‌ها فقط یک‌بار آپلود می‌شوند؛ کانال پشتیبانی بدون مصرف ترافیک اضافه کپی می‌شود!*"
    )

    rows = [
        [
            ikb_btn(
                text="✏️ تغییر کانال اصلی" if cfg["primary_id"] else "➕ ثبت کانال اصلی",
                callback_data="arch_pick:primary",
                style="primary",
            ),
            ikb_btn(
                text="✏️ تغییر پشتیبانی" if cfg["backup_id"] else "➕ ثبت پشتیبانی",
                callback_data="arch_pick:backup",
                style="primary",
            ),
        ],
    ]
    if cfg["primary_id"]:
        rows.append([
            ikb_btn("🧪 تست اصلی", callback_data="arch_test:primary"),
            ikb_btn("🗑 حذف اصلی", callback_data="arch_clear:primary", style="danger"),
        ])
    if cfg["backup_id"]:
        rows.append([
            ikb_btn("🧪 تست پشتیبانی", callback_data="arch_test:backup"),
            ikb_btn("🗑 حذف پشتیبانی", callback_data="arch_clear:backup", style="danger"),
        ])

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
            ikb_btn("🚀 API و سقف ۲ گیگ", callback_data="arch_2gb_info", style="primary"),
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
    ok, title, msg, resolved_id = await verify_channel_access(bot, chat_id)
    if ok and resolved_id and resolved_id != chat_id:
        await set_archive_channel(slot, resolved_id, title)
    await callback.answer(f"{'✅' if ok else '❌'} {title}: {msg}"[:190], show_alert=True)


async def _render_api_2gb_panel() -> tuple[str, InlineKeyboardMarkup]:
    cfg = await get_telegram_api_config()
    mt_ready = await mtproto_uploader.is_ready()
    api_id_str = f"🟢 `{cfg['api_id']}`" if cfg["api_id"] else "⚪ تنظیم نشده"
    api_hash_str = f"🟢 `{mask_secret(cfg['api_hash'])}`" if cfg["api_hash"] else "⚪ تنظیم نشده"
    local_url_str = f"🟢 `{cfg['local_api_url']}`" if cfg["local_api_url"] else "⚪ خاموش"
    comp_str = "🟢 روشن (بهینه‌سازی خودکار بالای ۵۰MB)" if cfg["auto_compress"] else "🔴 خاموش (ارسال مستقیم بدون فشرده‌سازی)"
    if mt_ready:
        mt_str = "🟢 فعال (آپلود خودکار تا ۲ گیگابایت بدون داکر و بدون exe!)"
    elif not is_telethon_installed():
        mt_str = "🔴 پکیج telethon نصب نیست"
    else:
        mt_str = "⚪ غیرفعال (کافیست API_ID و API_HASH را ثبت کنید)"

    text = (
        "🚀 **تنظیمات حجم، API و سقف ۲ گیگابایت**\n\n"
        f"• **آپلودر MTProto (پیشنهادی):** {mt_str}\n"
        f"• **فشرده‌سازی خودکار (>50MB):** {comp_str}\n"
        f"• **API_ID:** {api_id_str}\n"
        f"• **API_HASH:** {api_hash_str}\n"
        f"• **Local Bot API URL (اختیاری):** {local_url_str}\n\n"
        "💡 *فقط با ثبت `API_ID` و `API_HASH` همینجا، فایل‌های بالای ۵۰ مگابایت تا **۲ گیگابایت** خودکار بدون افت کیفیت و بدون نیاز به Docker یا exe آپلود می‌شوند!*"
    )

    rows = [
        [
            ikb_btn(
                f"فشرده‌سازی خودکار (>50MB): {'🟢 روشن' if cfg['auto_compress'] else '🔴 خاموش'}",
                callback_data="api_toggle_compress",
                style="success" if cfg["auto_compress"] else "danger",
            ),
        ],
        [
            ikb_btn("✏️ تغییر API_ID" if cfg["api_id"] else "➕ ثبت API_ID", callback_data="api_set:id", style="primary"),
            ikb_btn("✏️ تغییر API_HASH" if cfg["api_hash"] else "➕ ثبت API_HASH", callback_data="api_set:hash", style="primary"),
        ],
    ]
    if mt_ready:
        rows.append([
            ikb_btn("🧪 تست MTProto (سقف ۲ گیگ)", callback_data="api_test_mtproto", style="success"),
        ])
    rows.append([
        ikb_btn(
            "✏️ تغییر Local API URL" if cfg["local_api_url"] else "➕ ثبت Local API URL (اختیاری)",
            callback_data="api_set:url",
        ),
    ])
    if cfg["local_api_url"]:
        rows.append([
            ikb_btn("🧪 تست اتصال", callback_data="api_test_local"),
            ikb_btn("🗑 حذف URL", callback_data="api_clear:url", style="danger"),
        ])

    if cfg["api_id"] or cfg["api_hash"]:
        rows.append([
            ikb_btn("🗑 پاک کردن API_ID و API_HASH", callback_data="api_clear:creds", style="danger"),
        ])

    rows.append([
        ikb_btn("📖 راهنمای Local API", callback_data="api_local_guide", style="primary"),
        ikb_btn("🔙 بازگشت", callback_data="admin_archive"),
    ])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data == "api_test_mtproto")
async def cb_api_test_mtproto(callback: CallbackQuery):
    ok, msg = await mtproto_uploader.test_connection()
    await callback.answer(f"{'✅' if ok else '❌'} {msg}"[:190], show_alert=True)


@router.callback_query(F.data == "arch_2gb_info")
async def cb_arch_2gb_info(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    text, kb = await _render_api_2gb_panel()
    await safe_edit(callback.message, text, reply_markup=kb)
    await callback.answer()


@router.callback_query(F.data == "api_toggle_compress")
async def cb_api_toggle_compress(callback: CallbackQuery):
    new_val = await toggle_auto_compress()
    await callback.answer(
        f"فشرده‌سازی خودکار بالای ۵۰ مگ {'روشن ✅' if new_val else 'خاموش ⛔'} شد.",
        show_alert=True,
    )
    text, kb = await _render_api_2gb_panel()
    await safe_edit(callback.message, text, reply_markup=kb)


@router.callback_query(F.data == "api_local_guide")
async def cb_api_local_guide(callback: CallbackQuery):
    text = (
        "📖 **راهنمای ساده فعال‌سازی `LOCAL_BOT_API_URL` (سقف ۲ گیگ)**\n\n"
        "**گام ۱:** از سایت `https://my.telegram.org` مقادیر `API_ID` و `API_HASH` را بگیرید و همینجا در ربات ثبت کنید.\n\n"
        "**گام ۲ (سرور اوبونتو با Docker — ساده‌ترین):**\n"
        "داخل پوشه ربات دستور زیر را بزنید:\n"
        "`docker compose --profile local-api up -d --build`\n"
        "سپس در ربات `LOCAL_BOT_API_URL` را این مقدار بگذارید:\n"
        "`http://telegram-bot-api:8081`\n\n"
        "**گام ۲ جایگزین (اگر ربات بیرون داکر است):**\n"
        "سرور `telegram-bot-api` را روی پورت `8081` اجرا کنید:\n"
        "`docker run -d --name tg-api -p 127.0.0.1:8081:8081 -e TELEGRAM_API_ID=ID -e TELEGRAM_API_HASH=HASH -e TELEGRAM_LOCAL=1 aiogram/telegram-bot-api:latest`\n"
        "و در ربات آدرس زیر را ثبت کنید:\n"
        "`http://127.0.0.1:8081`\n\n"
        "**گام ۳:** دکمه **«🧪 تست اتصال»** را بزنید و ربات را یک‌بار **ری‌استارت** کنید!"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        ikb_btn("🔙 بازگشت", callback_data="arch_2gb_info", style="primary")
    ]])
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
            "• اگر ربات و Local API هر دو در Docker Compose هستند: `http://telegram-bot-api:8081`\n"
            "• اگر Local API روی همین سرور اجرا شده: `http://127.0.0.1:8081`\n\n"
            "💡 *هنوز راه‌اندازیش نکرده‌اید؟ در صفحه قبل روی «راهنمای نصب Local API» بزنید.*",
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
    val = _clean_chat_id_text(message.text or "")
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
    val = _clean_chat_id_text(message.text or "").lower()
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
        f"✅ **آدرس ذخیره شد و اتصال برقرار است!**\n_{safe_md(test_msg)}_\n🔄 برای فعال‌سازی روی ربات، یک‌بار ربات را **ری‌استارت** کنید."
        if ok else
        f"⚠️ **آدرس ذخیره شد، اما فعلاً در دسترس نیست:**\n_{safe_md(test_msg)}_\n💡 پس از راه‌اندازی سرور Local Bot API، دکمه **تست اتصال** را بزنید و ربات را ری‌استارت کنید."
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
        f"📡 **ثبت {slot_label}**\n\n"
        "فقط **آیدی عددی کانال** (مثال: `-1001234567890` یا حتی بدون `-100`) را همینجا بفرستید!\n"
        "*(یا یک پیام از کانال را فوروارد کنید / `@username` بفرستید / از دکمه پایین استفاده کنید.)*\n\n"
        "برای انصراف `/cancel` بزنید.",
        reply_markup=_channel_picker_keyboard(slot),
    )
    await callback.answer()


@router.message(ArchiveChannelState.waiting_primary, F.text == "❌ انصراف از انتخاب کانال")
@router.message(ArchiveChannelState.waiting_backup, F.text == "❌ انصراف از انتخاب کانال")
@router.message(ArchiveChannelState.waiting_primary, F.text == "/cancel")
@router.message(ArchiveChannelState.waiting_backup, F.text == "/cancel")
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

    raw_target = None
    # Method 1: Native Telegram Chat Picker button (chat_shared)
    if message.chat_shared:
        raw_target = message.chat_shared.chat_id
    # Method 2: Forwarded message from the private channel
    elif message.forward_origin and getattr(message.forward_origin, "chat", None):
        raw_target = message.forward_origin.chat.id
    elif getattr(message, "forward_from_chat", None):
        raw_target = message.forward_from_chat.id
    # Method 3: Numeric chat ID (with or without -100, strips hidden bidi/spaces!) or @username
    elif message.text:
        cleaned = _clean_chat_id_text(message.text)
        if re.fullmatch(r"-?\d{5,20}", cleaned):
            raw_target = cleaned
        elif cleaned.startswith("@") and len(cleaned) >= 4:
            try:
                ch = await bot.get_chat(cleaned)
                raw_target = ch.id
            except Exception as e:
                await safe_answer(
                    message,
                    f"⚠️ کانال `{safe_md(cleaned)}` یافت نشد ({safe_md(str(e)[:80])}).\n"
                    "لطفاً آیدی عددی (`-100...`) بفرستید یا یک پیام از کانال را فوروارد کنید.",
                    reply_markup=_channel_picker_keyboard(slot),
                )
                return

    if raw_target is None:
        await safe_answer(
            message,
            "⚠️ آیدی کانال شناسایی نشد.\n"
            "لطفاً آیدی عددی (مثلاً `-1001234567890`) بفرستید یا یک پیام از کانال فوروارد کنید.",
            reply_markup=_channel_picker_keyboard(slot),
        )
        return

    ok, title, status_msg, resolved_id = await verify_channel_access(bot, raw_target)
    if not ok or not resolved_id:
        await safe_answer(
            message,
            f"❌ **{safe_md(status_msg)}**\n\n"
            "لطفاً مطمئن شوید:\n"
            "• ربات در کانال **ادمین** است و دسترسی **Post Messages** دارد.\n"
            "• آیدی عددی صحیح است (مثال: `-1001234567890`).",
            reply_markup=_channel_picker_keyboard(slot),
        )
        return

    await set_archive_channel(slot, resolved_id, title)
    await state.clear()
    await safe_answer(
        message,
        f"✅ **{slot_label} با موفقیت ثبت شد!**\n\n"
        f"📢 نام: **{safe_md(title)}**\n"
        f"🆔 شناسه: `{resolved_id}`\n"
        f"🧪 وضعیت: {safe_md(status_msg)}",
        reply_markup=get_admin_reply_keyboard(),
    )
    text, kb = await _render_archive_panel()
    await safe_answer(message, text, reply_markup=kb)
