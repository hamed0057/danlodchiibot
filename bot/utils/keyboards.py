import urllib.parse
from typing import List, Optional
from aiogram.types import (
    ReplyKeyboardMarkup, KeyboardButton,
    InlineKeyboardMarkup, InlineKeyboardButton
)
from bot.database.models import MandatoryChannel

# Native Telegram Bot API 9.4+ colored button support ('primary' | 'success' | 'danger')
_HAS_KB_STYLE = "style" in getattr(KeyboardButton, "model_fields", {})
_HAS_IKB_STYLE = "style" in getattr(InlineKeyboardButton, "model_fields", {})


def kb_btn(text: str, style: Optional[str] = None, **kwargs) -> KeyboardButton:
    """Creates a Reply KeyboardButton with optional Telegram Bot API color style safely."""
    if style and _HAS_KB_STYLE:
        kwargs["style"] = style
    return KeyboardButton(text=text, **kwargs)


def ikb_btn(text: str, style: Optional[str] = None, **kwargs) -> InlineKeyboardButton:
    """Creates an InlineKeyboardButton with optional Telegram Bot API color style safely."""
    if style and _HAS_IKB_STYLE:
        kwargs["style"] = style
    return InlineKeyboardButton(text=text, **kwargs)


def get_main_keyboard(is_admin: bool = False) -> ReplyKeyboardMarkup:
    """Minimal, zero-clutter 3-button main menu; Settings/History/Support live inside My Account."""
    kb = [
        [
            kb_btn("📸 ابزار اینستا", style="primary"),
            kb_btn("👤 حساب من", style="success"),
        ],
        [
            kb_btn("❓ راهنما"),
        ],
    ]
    if is_admin:
        kb.insert(0, [kb_btn("👑 بازگشت به پنل مدیریت", style="danger")])
    return ReplyKeyboardMarkup(
        keyboard=kb,
        resize_keyboard=True,
        input_field_placeholder="لینک یا @آیدی بفرستید..."
    )


def get_help_inline_keyboard() -> InlineKeyboardMarkup:
    """Interactive action bar under Help: platform examples, inline music search, free quota."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            ikb_btn("🌐 پلتفرم‌ها و نمونه لینک‌ها", callback_data="show_platforms", style="primary"),
        ],
        [
            ikb_btn("🔎 جستجوی آهنگ", switch_inline_query_current_chat="", style="success"),
            ikb_btn("🎁 سهمیه رایگان", callback_data="acc_referral"),
        ],
    ])


def get_platforms_keyboard(active_tab: str = "all") -> InlineKeyboardMarkup:
    """Interactive colored platform showcase keyboard (edits in place without spamming chat)."""
    def _tab(key: str, label: str) -> InlineKeyboardButton:
        is_active = (active_tab == key)
        return ikb_btn(
            f"✓ {label}" if is_active else label,
            callback_data=f"plat_tab:{key}",
            style="primary" if is_active else None
        )

    rows = [
        [_tab("instagram", "اینستاگرام"), _tab("tiktok", "تیک‌تاک"), _tab("spotify", "اسپاتیفای")],
        [_tab("pinterest", "پینترست"), _tab("soundcloud", "ساندکلود"), _tab("reddit", "ردیت")],
        [
            ikb_btn("🔎 جستجوی اینلاین", switch_inline_query_current_chat="", style="success"),
            ikb_btn("🔙 راهنما", callback_data="open_help"),
        ],
    ]
    if active_tab != "all":
        rows.append([
            ikb_btn("📋 نمای کلی همه پلتفرم‌ها", callback_data="plat_tab:all", style="primary"),
        ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def get_ig_tools_keyboard() -> InlineKeyboardMarkup:
    """Clean colored hub for Instagram-specific tools (short labels, zero clipping)."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            ikb_btn("📸 استوری مخفی", callback_data="ig_tool:story", style="primary"),
            ikb_btn("🌟 هایلایت‌ها", callback_data="ig_tool:highlight", style="primary"),
        ],
        [
            ikb_btn("👤 پروفایل HD", callback_data="ig_tool:profile", style="success"),
            ikb_btn("👀 استوریچک", callback_data="ig_tool:monitor"),
        ],
    ])


def get_admin_reply_keyboard() -> ReplyKeyboardMarkup:
    """Deprecated compatibility stub — admin panel is now 100% glass (inline)."""
    return ReplyKeyboardMarkup(
        keyboard=[[kb_btn("👑 پنل مدیریت", style="primary")]],
        resize_keyboard=True,
    )


def get_account_menu_keyboard() -> InlineKeyboardMarkup:
    """Color-coded inline sub-menu under My Account (Settings, History, Support, Referral)."""
    kb = [
        [
            ikb_btn("🎁 دعوت دوستان (+سهمیه دائمی)", callback_data="acc_referral", style="success")
        ],
        [
            ikb_btn("⚙️ تنظیمات", callback_data="open_user_settings"),
            ikb_btn("📚 تاریخچه", callback_data="acc_history")
        ],
        [
            ikb_btn("💬 پشتیبانی", callback_data="open_support", style="primary"),
            ikb_btn("🔄 بروزرسانی حساب", callback_data="acc_refresh")
        ]
    ]
    return InlineKeyboardMarkup(inline_keyboard=kb)


def get_referral_keyboard(bot_username: str, user_id: int, show_back: bool = True) -> InlineKeyboardMarkup:
    """Returns colored share invite link button + back button."""
    bot_name = bot_username or "bot"
    ref_link = f"https://t.me/{bot_name}?start={user_id}"
    share_text = (
        "🔥 دانلود هوشمند و رایگان از اینستاگرام، تیک‌تاک، اسپاتیفای، پینترست، ساندکلود و ردیت با ربات «دانلودچی»!\n\n"
        f"👇 وارد شو و رایگان دانلود کن:\n{ref_link}"
    )
    share_url = f"https://t.me/share/url?url={urllib.parse.quote(ref_link)}&text={urllib.parse.quote(share_text)}"

    kb = [
        [ikb_btn("📤 اشتراک‌گذاری لینک دعوت", url=share_url, style="success")],
        [ikb_btn("🔄 تازه‌سازی آمار دعوت", callback_data="refresh_referral", style="primary")]
    ]
    if show_back:
        kb.append([ikb_btn("🔙 بازگشت به حساب", callback_data="acc_back")])
    return InlineKeyboardMarkup(inline_keyboard=kb)


def get_quota_exceeded_keyboard(bot_username: str, user_id: int) -> InlineKeyboardMarkup:
    """Returns colored share invite link button + view account button when quota is exhausted."""
    bot_name = bot_username or "bot"
    ref_link = f"https://t.me/{bot_name}?start={user_id}"
    share_text = (
        "📥 دانلود سریع، رایگان و باکیفیت از اینستاگرام، تیک‌تاک، اسپاتیفای، پینترست، ساندکلود و ردیت با ربات «دانلودچی» 🚀\n\n"
        f"👇 همین حالا وارد شو:\n{ref_link}"
    )
    share_url = f"https://t.me/share/url?url={urllib.parse.quote(ref_link)}&text={urllib.parse.quote(share_text)}"

    kb = [
        [
            ikb_btn(
                "🚀 ارسال لینک دعوت (+سهمیه دائمی)",
                url=share_url,
                style="success"
            )
        ],
        [
            ikb_btn(
                "👤 مشاهده حساب و سهمیه‌ها",
                callback_data="acc_back",
                style="primary"
            )
        ]
    ]
    return InlineKeyboardMarkup(inline_keyboard=kb)


def get_force_join_keyboard(channels: List[MandatoryChannel]) -> InlineKeyboardMarkup:
    """Returns colored inline buttons for required sponsor channels + green verify button."""
    buttons = []
    for ch in channels:
        btn_text = "📢 عضویت در کانال حامی" if len(channels) == 1 else f"📢 عضویت در {ch.title}"
        buttons.append([
            ikb_btn(btn_text, url=ch.invite_link, style="primary")
        ])
    buttons.append([
        ikb_btn("✅ عضو شدم (ادامه دانلود)", callback_data="check_force_join", style="success")
    ])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def get_admin_main_keyboard() -> InlineKeyboardMarkup:
    """Clean, compact, 100% glass (inline) Admin Panel — fits cleanly on one screen (5 rows)."""
    kb = [
        [
            ikb_btn("📊 داشبورد و آمار", callback_data="admin_dashboard", style="primary"),
            ikb_btn("🧾 گزارش فعالیت‌ها", callback_data="admin_activity", style="primary"),
        ],
        [
            ikb_btn("👀 استوری‌چک کاربران", callback_data="admin_story_monitors"),
            ikb_btn("📂 آرشیو دانلودها", callback_data="admin_downloads"),
        ],
        [
            ikb_btn("👥 کاربران و گروه‌ها", callback_data="admin_hub_users"),
            ikb_btn("💬 پیام و پشتیبانی", callback_data="admin_hub_comms"),
        ],
        [
            ikb_btn("⚙️ تنظیمات ربات", callback_data="admin_hub_settings"),
            ikb_btn("🛠 سیستم و سرور", callback_data="admin_hub_system"),
        ],
        [
            ikb_btn("👤 حالت کاربر", callback_data="admin_switch_user"),
            ikb_btn("❌ بستن پنل", callback_data="admin_close", style="danger"),
        ],
    ]
    return InlineKeyboardMarkup(inline_keyboard=kb)


def get_admin_hub_keyboard(hub: str) -> InlineKeyboardMarkup:
    """Sub-menu glass keyboards for categorized admin panel sections."""
    hubs = {
        "users": [
            [
                ikb_btn("👥 مدیریت کاربران", callback_data="admin_users", style="primary"),
                ikb_btn("🏢 گروه‌ها", callback_data="admin_groups"),
            ],
            [
                ikb_btn("🛡 درخواست‌های معافیت ۵۰۰ کانال", callback_data="admin_exemptions"),
            ],
        ],
        "comms": [
            [
                ikb_btn("💬 تیکت‌های پشتیبانی", callback_data="admin_tickets", style="primary"),
                ikb_btn("📢 ارسال همگانی", callback_data="admin_broadcast", style="success"),
            ],
            [
                ikb_btn("📢 کانال‌های اجباری", callback_data="admin_channels"),
                ikb_btn("📅 گزارش روزانه", callback_data="admin_daily_report"),
            ],
        ],
        "settings": [
            [
                ikb_btn("🌐 مدیریت پلتفرم‌ها", callback_data="admin_platforms", style="primary"),
                ikb_btn("🍪 اکانت‌ها و کوکی‌ها", callback_data="admin_cookies"),
            ],
            [
                ikb_btn("⚙️ تنظیم سهمیه", callback_data="admin_quota_settings"),
                ikb_btn("🎬 تنظیم استوری", callback_data="admin_story_settings"),
            ],
        ],
        "system": [
            [
                ikb_btn("🗄 کانال‌های آرشیو و سقف ۲ گیگ", callback_data="admin_archive", style="primary"),
            ],
            [
                ikb_btn("📦 بکاپ و بازیابی", callback_data="admin_backup", style="success"),
                ikb_btn("🖥️ وضعیت سرور", callback_data="admin_monitoring"),
            ],
        ],
    }
    rows = list(hubs.get(hub, []))
    rows.append([ikb_btn("🔙 بازگشت به پنل اصلی", callback_data="admin_menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)
