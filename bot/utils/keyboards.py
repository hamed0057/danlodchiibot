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
    """Redesigned, uncluttered, color-coded main menu for multi-platform downloading."""
    kb = [
        [
            kb_btn("🌐 پلتفرم‌ها و دانلود سریع", style="primary"),
            kb_btn("📸 استوری و هایلایت", style="primary"),
        ],
        [
            kb_btn("👤 حساب من و سهمیه", style="success"),
            kb_btn("⚙️ تنظیمات"),
        ],
        [
            kb_btn("📚 تاریخچه"),
            kb_btn("❓ راهنما"),
            kb_btn("💬 پشتیبانی"),
        ],
    ]
    if is_admin:
        kb.insert(0, [kb_btn("👑 بازگشت به پنل مدیریت", style="danger")])
    return ReplyKeyboardMarkup(
        keyboard=kb,
        resize_keyboard=True,
        input_field_placeholder="لینک اینستا، تیک‌تاک، اسپاتیفای، پینترست، ساندکلود یا ردیت را بفرستید..."
    )


def get_welcome_inline_keyboard(bot_username: str) -> InlineKeyboardMarkup:
    """Clean colored quick-action bar attached directly to /start message."""
    rows = [
        [
            ikb_btn("🌐 لیست پلتفرم‌ها و نمونه‌ها", callback_data="show_platforms", style="primary"),
            ikb_btn("🔎 جستجوی اینلاین", switch_inline_query_current_chat="", style="success"),
        ],
        [
            ikb_btn("📸 ابزارهای اینستاگرام (استوری/هایلایت)", callback_data="open_ig_tools"),
            ikb_btn("🎁 افزایش سهمیه رایگان", callback_data="acc_referral", style="success"),
        ],
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def get_platforms_keyboard(active_tab: str = "all") -> InlineKeyboardMarkup:
    """Interactive colored platform showcase keyboard (edits in place without spamming chat)."""
    def _tab(key: str, label: str) -> InlineKeyboardButton:
        is_active = (active_tab == key)
        return ikb_btn(
            f"• {label}" if is_active else label,
            callback_data=f"plat_tab:{key}",
            style="primary" if is_active else None
        )

    rows = [
        [_tab("instagram", "📸 اینستاگرام"), _tab("tiktok", "🎵 تیک‌تاک"), _tab("spotify", "🎧 اسپاتیفای")],
        [_tab("pinterest", "📌 پینترست"), _tab("soundcloud", "☁️ ساندکلود"), _tab("reddit", "👽 ردیت")],
        [
            ikb_btn("🔎 تست حالت اینلاین (جستجوی آهنگ و لینک)", switch_inline_query_current_chat="", style="success"),
        ],
        [
            ikb_btn("📋 نمای کلی همه پلتفرم‌ها", callback_data="plat_tab:all", style="primary" if active_tab == "all" else None),
        ],
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def get_ig_tools_keyboard() -> InlineKeyboardMarkup:
    """Clean colored hub for Instagram-specific tools (Stories, Highlights, HD Profile, StoryCheck)."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            ikb_btn("📸 مشاهده استوری مخفی", callback_data="ig_tool:story", style="primary"),
            ikb_btn("🌟 دانلود هایلایت‌ها", callback_data="ig_tool:highlight", style="primary"),
        ],
        [
            ikb_btn("👤 عکس پروفایل HD", callback_data="ig_tool:profile", style="success"),
            ikb_btn("👀 استوریچک (اعلان خودکار)", callback_data="ig_tool:monitor", style="success"),
        ],
    ])


def get_admin_reply_keyboard() -> ReplyKeyboardMarkup:
    """Dedicated color-coded persistent reply keyboard for bot administrators."""
    kb = [
        [kb_btn("👑 پنل مدیریت", style="primary"), kb_btn("📊 داشبورد و آمار", style="primary")],
        [kb_btn("👥 مدیریت کاربران"), kb_btn("📢 ارسال همگانی", style="success")],
        [kb_btn("📢 کانال‌های اجباری"), kb_btn("💬 تیکت‌های پشتیبانی")],
        [kb_btn("🍪 اکانت‌ها و کوکی‌ها"), kb_btn("⚙️ تنظیمات سهمیه")],
        [kb_btn("📦 پشتیبان‌گیری سریع", style="success"), kb_btn("🖥️ وضعیت سرور")],
        [kb_btn("🔄 رفتن به حالت کاربر (تست دانلود)", style="danger")]
    ]
    return ReplyKeyboardMarkup(keyboard=kb, resize_keyboard=True)


def get_account_menu_keyboard() -> InlineKeyboardMarkup:
    """Color-coded inline sub-menu keyboard under My Account."""
    kb = [
        [
            ikb_btn("🎁 دعوت دوستان (افزایش دائمی سهمیه)", callback_data="acc_referral", style="success")
        ],
        [
            ikb_btn("⚙️ تنظیمات دانلود", callback_data="open_user_settings", style="primary"),
            ikb_btn("📚 تاریخچه دانلودها", callback_data="acc_history", style="primary")
        ],
        [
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
        [ikb_btn("📤 اشتراک‌گذاری لینک دعوت با دوستان", url=share_url, style="success")],
        [ikb_btn("🔄 تازه‌سازی آمار دعوت", callback_data="refresh_referral", style="primary")]
    ]
    if show_back:
        kb.append([ikb_btn("🔙 بازگشت به حساب کاربری", callback_data="acc_back")])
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
                "🚀 ارسال لینک دعوت برای دوستان (+سهمیه دائمی)",
                url=share_url,
                style="success"
            )
        ],
        [
            ikb_btn(
                "👤 مشاهده وضعیت حساب و سهمیه‌ها",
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
        btn_text = "📢 ورود و عضویت در کانال" if len(channels) == 1 else f"📢 عضویت در کانال: {ch.title}"
        buttons.append([
            ikb_btn(btn_text, url=ch.invite_link, style="primary")
        ])
    buttons.append([
        ikb_btn("✅ عضو شدم (ادامه دانلود)", callback_data="check_force_join", style="success")
    ])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def get_admin_main_keyboard() -> InlineKeyboardMarkup:
    """Main Admin Panel Color-Coded Inline Keyboard."""
    kb = [
        [
            ikb_btn("📊 داشبورد لحظه‌ای", callback_data="admin_dashboard", style="primary"),
            ikb_btn("📅 گزارش جامع روزانه", callback_data="admin_daily_report", style="primary")
        ],
        [
            ikb_btn("👥 مدیریت کاربران", callback_data="admin_users"),
            ikb_btn("🏢 مدیریت گروه‌ها", callback_data="admin_groups")
        ],
        [
            ikb_btn("🛡 معافیت‌های ۵۰۰ کانال", callback_data="admin_exemptions"),
            ikb_btn("🍪 اکانت‌ها و کوکی‌ها", callback_data="admin_cookies")
        ],
        [
            ikb_btn("📢 ارسال همگانی هدفمند", callback_data="admin_broadcast", style="success"),
            ikb_btn("📢 کانال‌های اجباری", callback_data="admin_channels")
        ],
        [
            ikb_btn("⚙️ تنظیمات سهمیه و دانلود", callback_data="admin_quota_settings"),
            ikb_btn("🎬 تنظیمات استوری", callback_data="admin_story_settings")
        ],
        [
            ikb_btn("💬 تیکت‌های پشتیبانی", callback_data="admin_tickets"),
            ikb_btn("📂 آرشیو دانلودها", callback_data="admin_downloads")
        ],
        [
            ikb_btn("📦 پشتیبان‌گیری و بازیابی", callback_data="admin_backup", style="success"),
            ikb_btn("🖥️ مانیتورینگ سرور", callback_data="admin_monitoring")
        ],
        [
            ikb_btn("❌ بستن پنل", callback_data="admin_close", style="danger")
        ]
    ]
    return InlineKeyboardMarkup(inline_keyboard=kb)
