import urllib.parse
from typing import List
from aiogram.types import (
    ReplyKeyboardMarkup, KeyboardButton,
    InlineKeyboardMarkup, InlineKeyboardButton
)
from bot.database.models import MandatoryChannel

def get_main_keyboard(is_admin: bool = False) -> ReplyKeyboardMarkup:
    """Returns compact, uncluttered user main menu keyboard."""
    kb = [
        [KeyboardButton(text="🎬 دانلود ریلز و پست"), KeyboardButton(text="📸 مشاهده و دانلود استوری")],
        [KeyboardButton(text="🌟 دانلود هایلایت‌ها"), KeyboardButton(text="👤 عکس پروفایل HD")],
        [KeyboardButton(text="👀 استوریچک"), KeyboardButton(text="⚙️ تنظیمات")],
        [KeyboardButton(text="👤 حساب من"), KeyboardButton(text="💬 پشتیبانی"), KeyboardButton(text="❓ راهنما")]
    ]
    if is_admin:
        kb.insert(0, [KeyboardButton(text="👑 بازگشت به پنل مدیریت")])
    return ReplyKeyboardMarkup(keyboard=kb, resize_keyboard=True)


def get_admin_reply_keyboard() -> ReplyKeyboardMarkup:
    """Dedicated persistent reply keyboard for bot administrators."""
    kb = [
        [KeyboardButton(text="👑 پنل مدیریت"), KeyboardButton(text="📊 داشبورد و آمار")],
        [KeyboardButton(text="👥 مدیریت کاربران"), KeyboardButton(text="📢 ارسال همگانی")],
        [KeyboardButton(text="📢 کانال‌های اجباری"), KeyboardButton(text="💬 تیکت‌های پشتیبانی")],
        [KeyboardButton(text="🍪 اکانت‌ها و کوکی‌ها"), KeyboardButton(text="⚙️ تنظیمات سهمیه")],
        [KeyboardButton(text="📦 پشتیبان‌گیری سریع"), KeyboardButton(text="🖥️ وضعیت سرور")],
        [KeyboardButton(text="🔄 رفتن به حالت کاربر (تست دانلود)")]
    ]
    return ReplyKeyboardMarkup(keyboard=kb, resize_keyboard=True)



def get_account_menu_keyboard() -> InlineKeyboardMarkup:
    """Inline sub-menu keyboard under My Account."""
    kb = [
        [
            InlineKeyboardButton(text="🎁 دعوت دوستان (افزایش دائمی سهمیه)", callback_data="acc_referral")
        ],
        [
            InlineKeyboardButton(text="⚙️ تنظیمات اختصاصی دانلود", callback_data="open_user_settings"),
            InlineKeyboardButton(text="📚 تاریخچه دانلودها", callback_data="acc_history")
        ],
        [
            InlineKeyboardButton(text="🔄 بروزرسانی حساب", callback_data="acc_refresh")
        ]
    ]
    return InlineKeyboardMarkup(inline_keyboard=kb)



def get_referral_keyboard(bot_username: str, user_id: int, show_back: bool = True) -> InlineKeyboardMarkup:
    """Returns share invite link button + back button."""
    bot_name = bot_username or "bot"
    ref_link = f"https://t.me/{bot_name}?start={user_id}"
    share_text = f"🔥 سریع‌ترین و باکیفیت‌ترین ربات دانلود از اینستاگرام (پست، ریلز، استوری و عکس پروفایل)!\n\n👇 وارد شو و رایگان دانلود کن:\n{ref_link}"
    share_url = f"https://t.me/share/url?url={urllib.parse.quote(ref_link)}&text={urllib.parse.quote(share_text)}"
    
    kb = [
        [InlineKeyboardButton(text="📤 اشتراک‌گذاری لینک دعوت با دوستان", url=share_url)],
        [InlineKeyboardButton(text="🔄 تازه‌سازی آمار دعوت", callback_data="refresh_referral")]
    ]
    if show_back:
        kb.append([InlineKeyboardButton(text="🔙 بازگشت به حساب کاربری", callback_data="acc_back")])
    return InlineKeyboardMarkup(inline_keyboard=kb)


def get_quota_exceeded_keyboard(bot_username: str, user_id: int) -> InlineKeyboardMarkup:
    """Returns share invite link button + view account button when quota is exhausted."""
    bot_name = bot_username or "bot"
    ref_link = f"https://t.me/{bot_name}?start={user_id}"
    share_text = (
        "📥 دانلود سریع، رایگان و باکیفیت از اینستاگرام (پست، ریلز، استوری و عکس پروفایل) با ربات «دانلودچی» 🚀\n\n"
        f"👇 همین حالا وارد شو:\n{ref_link}"
    )
    share_url = f"https://t.me/share/url?url={urllib.parse.quote(ref_link)}&text={urllib.parse.quote(share_text)}"
    
    kb = [
        [
            InlineKeyboardButton(
                text="🚀 ارسال لینک دعوت برای دوستان (Share)",
                url=share_url
            )
        ],
        [
            InlineKeyboardButton(
                text="👤 مشاهده وضعیت حساب و سهمیه‌ها",
                callback_data="acc_back"
            )
        ]
    ]
    return InlineKeyboardMarkup(inline_keyboard=kb)


def get_force_join_keyboard(channels: List[MandatoryChannel]) -> InlineKeyboardMarkup:
    """Returns clean inline buttons for required sponsor channels + verify button."""
    buttons = []
    for idx, ch in enumerate(channels, 1):
        btn_text = "📢 ورود و عضویت در کانال" if len(channels) == 1 else f"📢 عضویت در کانال: {ch.title}"
        buttons.append([
            InlineKeyboardButton(text=btn_text, url=ch.invite_link)
        ])
    buttons.append([
        InlineKeyboardButton(text="✅ عضو شدم (ادامه دانلود)", callback_data="check_force_join")
    ])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def get_admin_main_keyboard() -> InlineKeyboardMarkup:
    """Main Admin Panel Inline Keyboard."""
    kb = [
        [
            InlineKeyboardButton(text="📊 داشبورد لحظه‌ای", callback_data="admin_dashboard"),
            InlineKeyboardButton(text="📅 گزارش جامع روزانه", callback_data="admin_daily_report")
        ],
        [
            InlineKeyboardButton(text="👥 مدیریت کاربران", callback_data="admin_users"),
            InlineKeyboardButton(text="🏢 مدیریت گروه‌ها", callback_data="admin_groups")
        ],
        [
            InlineKeyboardButton(text="🛡 معافیت‌های ۵۰۰ کانال", callback_data="admin_exemptions"),
            InlineKeyboardButton(text="🍪 اکانت‌ها و کوکی‌ها", callback_data="admin_cookies")
        ],
        [
            InlineKeyboardButton(text="📢 ارسال همگانی هدفمند", callback_data="admin_broadcast"),
            InlineKeyboardButton(text="📢 کانال‌های اجباری", callback_data="admin_channels")
        ],
        [
            InlineKeyboardButton(text="⚙️ تنظیمات سهمیه و دانلود", callback_data="admin_quota_settings"),
            InlineKeyboardButton(text="🎬 تنظیمات استوری", callback_data="admin_story_settings")
        ],
        [
            InlineKeyboardButton(text="💬 تیکت‌های پشتیبانی", callback_data="admin_tickets"),
            InlineKeyboardButton(text="📂 آرشیو دانلودها", callback_data="admin_downloads")
        ],
        [
            InlineKeyboardButton(text="📦 پشتیبان‌گیری و بازیابی", callback_data="admin_backup"),
            InlineKeyboardButton(text="🖥️ مانیتورینگ سرور", callback_data="admin_monitoring")
        ],
        [
            InlineKeyboardButton(text="❌ بستن پنل", callback_data="admin_close")
        ]
    ]
    return InlineKeyboardMarkup(inline_keyboard=kb)
