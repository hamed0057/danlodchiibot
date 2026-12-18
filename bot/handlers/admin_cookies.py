import io
import logging
from aiogram import Router, F, Bot
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton, Document
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup

from bot.config import settings
from bot.downloader.account_pool import account_pool
from bot.utils.telegram_helpers import safe_answer, safe_edit

logger = logging.getLogger(__name__)
router = Router(name="admin_cookies_router")

def is_admin_filter(event) -> bool:
    user = event.from_user
    return user is not None and settings.is_admin(user.id)

router.message.filter(is_admin_filter)
router.callback_query.filter(is_admin_filter)

class AdminCookieState(StatesGroup):
    waiting_for_cookie = State()
    waiting_for_cookie_proxy = State()


@router.callback_query(F.data == "admin_cookies")
async def cb_admin_cookies(callback: CallbackQuery, state: FSMContext = None):
    if state:
        await state.clear()
    summary = account_pool.get_status_summary()

    lines = [
        "🍪 **مدیریت استخر اکانت‌ها و کوکی‌های اینستاگرام**\n",
        "⚡ **حالت هوشمند بدون‌اکانت (Cookieless-First) فعال است:**",
        "• ریلز، پست (عکس/ویدیو)، آلبوم و عکس پروفایل **بدون نیاز به اکانت** دانلود می‌شوند.",
        "• اکانت‌های زیر **فقط** برای **استوری، هایلایت، استوریچک** و پست‌های دارای محدودیت سنی مصرف می‌شوند.\n",
        f"📁 کل فایل‌های کوکی: **{summary['total_accounts']} اکانت**",
        f"🟢 آماده و فعال: **{summary['healthy_accounts']}**",
        f"⏳ دارای محدودیت ساعتی (استراحت): **{summary['cooldown_accounts']}**",
        f"🔴 غیرفعال / نیازمند لاگین: **{summary.get('disabled_accounts', 0)}**\n",
        "⏱ **وضعیت ضد بن و محدودیت‌های ساعتی:**",
        f"• تاخیر تصادفی انسانی: **{settings.ANTI_BAN_MIN_JITTER} تا {settings.ANTI_BAN_MAX_JITTER} ثانیه**",
        "• زمان استراحت در ریت‌لیمیت ساعتی: **۳۰ دقیقه**",
        "• سقف استاندارد درخواست هر اکانت: **~۱۰۰ درخواست در ساعت**\n"
    ]

    buttons = []
    if summary["accounts"]:
        lines.append("📋 **لیست و جزئیات وضعیت اکانت‌ها:**")
        for acc in summary["accounts"]:
            if acc["is_disabled"]:
                status = f"🔴 غیرفعال ({acc.get('error_reason') or 'نیاز به لاگین مجدد'})"
            elif acc["cooling_down"]:
                status = f"⏳ دارای محدودیت ساعتی ({acc.get('remaining_cooldown_str', 'در استراحت')} مانده)"
            else:
                status = "🟢 سالم و فعال (بدون محدودیت)"

            uname_str = f" (@{acc['username']})" if acc.get('username') else ""
            hourly = acc.get('hourly_requests', 0)
            proxy_val = acc.get('proxy', 'سراسری / پیش‌فرض')
            lines.append(
                f"• `{acc['name']}`{uname_str}:\n"
                f"   وضعیت: {status}\n"
                f"   🌐 پروکسی: `{proxy_val}`\n"
                f"   📊 درخواست‌های ۱ ساعت اخیر: **{hourly}** | کل: ✅ {acc['successful_requests']}  ❌ {acc['failed_requests']}\n"
            )
            buttons.append([
                InlineKeyboardButton(text=f"🌐 پروکسی: {acc['name'][:10]}", callback_data=f"set_proxy:{acc['name']}"),
                InlineKeyboardButton(text=f"🗑 حذف {acc['name'][:10]}", callback_data=f"del_cookie:{acc['name']}")
            ])
    else:
        lines.append(
            "⚠️ هیچ کوکی‌ای ثبت نشده است.\n"
            "برای افزودن اکانت، دکمه زیر را بزنید و فایل cookies.txt را ارسال فرمایید."
        )

    buttons.append([
        InlineKeyboardButton(text="➕ افزودن اکانت جدید (فایل یا متن)", callback_data="prompt_add_cookie")
    ])
    buttons.append([
        InlineKeyboardButton(text="🧪 تست سلامت و محدودیت ساعتی", callback_data="test_all_cookies"),
        InlineKeyboardButton(text="🔄 ریست محدودیت‌ها (تلاش مجدد)", callback_data="reset_cooldowns")
    ])
    buttons.append([
        InlineKeyboardButton(text="🔄 اسکن مجدد پوشه", callback_data="reload_cookies"),
        InlineKeyboardButton(text="🔙 بازگشت به منوی اصلی", callback_data="admin_menu")
    ])

    await safe_edit(callback.message, "\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


@router.callback_query(F.data == "prompt_add_cookie")
async def cb_prompt_add_cookie(callback: CallbackQuery, state: FSMContext):
    await state.set_state(AdminCookieState.waiting_for_cookie)
    text = (
        "➕ **افزودن اکانت اینستاگرام جدید**\n\n"
        "شما می‌توانید به یکی از دو روش زیر کوکی اکانت را ثبت کنید:\n\n"
        "۱. **ارسال فایل:** فایل متنی `cookies.txt` یا `cookies.json` را همینجا ارسال فرمایید.\n"
        "۲. **ارسال متن:** متن محتوای کوکی یا رشته SessionID را در چت ارسال (Paste) کنید.\n\n"
        "💡 ربات بلافاصله کوکی را تست کرده و به استخر اکانت‌ها اضافه خواهد کرد."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="❌ انصراف", callback_data="admin_cookies")
    ]])
    await safe_edit(callback.message, text, reply_markup=kb)


@router.message(AdminCookieState.waiting_for_cookie, F.document)
async def process_cookie_document(message: Message, state: FSMContext, bot: Bot):
    doc: Document = message.document
    if not (doc.file_name.endswith('.txt') or doc.file_name.endswith('.json')):
        await message.answer("⚠️ لطفاً فایل متنی با فرمت `.txt` یا `.json` ارسال کنید.")
        return

    file_io = io.BytesIO()
    await bot.download(doc.file_id, destination=file_io)
    content = file_io.getvalue().decode('utf-8', errors='ignore')

    success, msg, filename = account_pool.save_cookie_content(content, filename_hint=doc.file_name)
    await state.clear()

    if not success:
        await message.answer(f"❌ خطا در ذخیره کوکی:\n{msg}")
        return

    # Run quick test
    acc = next((a for a in account_pool._accounts if a.name == filename), None)
    test_result = ""
    if acc:
        ok, res_str = await account_pool.test_account(acc)
        test_result = f"\n🧪 نتیجه تست اتصال: {res_str}"

    await safe_answer(message, f"✅ {msg}{test_result}")


@router.message(AdminCookieState.waiting_for_cookie, F.text)
async def process_cookie_text(message: Message, state: FSMContext):
    content = message.text.strip()
    if len(content) < 15:
        await message.answer("⚠️ متن وارد شده خیلی کوتاه است. لطفاً کوکی کامل را ارسال فرمایید.")
        return

    success, msg, filename = account_pool.save_cookie_content(content)
    await state.clear()

    if not success:
        await message.answer(f"❌ خطا در ذخیره کوکی:\n{msg}")
        return

    acc = next((a for a in account_pool._accounts if a.name == filename), None)
    test_result = ""
    if acc:
        ok, res_str = await account_pool.test_account(acc)
        test_result = f"\n🧪 نتیجه تست اتصال: {res_str}"

    await safe_answer(message, f"✅ {msg}{test_result}")


@router.callback_query(F.data == "test_all_cookies")
async def cb_test_all_cookies(callback: CallbackQuery):
    if not account_pool._accounts:
        await callback.answer("هیچ اکانتی برای تست وجود ندارد.", show_alert=True)
        return

    await callback.answer("⏳ در حال تست اتصال و بررسی محدودیت‌های ساعتی...")
    lines = ["🧪 **گزارش تست سلامت، اعتبار لاگین و بررسی ریت‌لیمیت ساعتی:**\n"]

    for acc in account_pool._accounts:
        ok, desc = await account_pool.test_account(acc)
        hourly = acc.hourly_requests_count
        lines.append(
            f"👤 `{acc.name}`:\n"
            f"{desc}\n"
            f"📊 مصرف ۱ ساعت اخیر: **{hourly} درخواست**\n"
        )

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔄 ریست محدودیت‌ها (تلاش مجدد)", callback_data="reset_cooldowns")],
        [InlineKeyboardButton(text="🔙 بازگشت به مدیریت اکانت‌ها", callback_data="admin_cookies")]
    ])
    await safe_edit(callback.message, "\n".join(lines), reply_markup=kb)


@router.callback_query(F.data == "reset_cooldowns")
async def cb_reset_cooldowns(callback: CallbackQuery, state: FSMContext):
    count = account_pool.reset_cooldowns()
    await callback.answer(f"✅ محدودیت {count} اکانت ریست شد و آماده استفاده شدند.", show_alert=True)
    await cb_admin_cookies(callback, state)


@router.callback_query(F.data.startswith("del_cookie:"))
async def cb_del_cookie(callback: CallbackQuery):
    filename = callback.data.split(":", 1)[1]
    target_path = settings.COOKIES_DIR / filename
    if target_path.exists():
        try:
            target_path.unlink()
            account_pool.reload_accounts()
            await callback.answer(f"✅ فایل {filename} با موفقیت حذف شد.", show_alert=True)
        except Exception as e:
            await callback.answer(f"خطا در حذف فایل: {e}", show_alert=True)
    else:
        await callback.answer("فایل یافت نشد.", show_alert=True)

    await cb_admin_cookies(callback, state=None)


@router.callback_query(F.data == "reload_cookies")
async def cb_reload_cookies(callback: CallbackQuery, state: FSMContext):
    account_pool.reload_accounts()
    await callback.answer("🔄 کوکی‌ها با موفقیت دوباره اسکن و بارگذاری شدند.", show_alert=True)
    await cb_admin_cookies(callback, state)


@router.callback_query(F.data.startswith("set_proxy:"))
async def cb_set_proxy(callback: CallbackQuery, state: FSMContext):
    account_name = callback.data.split(":", 1)[1]
    await state.update_data(target_cookie_name=account_name)
    await state.set_state(AdminCookieState.waiting_for_cookie_proxy)

    text = (
        f"🌐 **تنظیم پروکسی اختصاصی برای اکانت:** `{account_name}`\n\n"
        "لطفاً آدرس کامل پروکسی را با فرمت استاندارد ارسال فرمایید:\n"
        "• نمونه HTTP: `http://user:pass@1.2.3.4:8080`\n"
        "• نمونه SOCKS5: `socks5://user:pass@1.2.3.4:1080`\n\n"
        "💡 جهت حذف پروکسی اختصاصی این اکانت و بازگشت به پروکسی سراسری، کلمه **«حذف»** را بفرستید."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="❌ انصراف", callback_data="admin_cookies")
    ]])
    await safe_edit(callback.message, text, reply_markup=kb)


@router.message(AdminCookieState.waiting_for_cookie_proxy, F.text)
async def receive_cookie_proxy(message: Message, state: FSMContext):
    data = await state.get_data()
    account_name = data.get("target_cookie_name")
    if not account_name:
        await state.clear()
        await message.answer("⚠️ اطلاعات اکانت یافت نشد.")
        return

    text = message.text.strip()
    if text == "حذف" or text.lower() == "remove":
        account_pool.remove_account_proxy(account_name)
        await state.clear()
        await safe_answer(message, f"✅ پروکسی اختصاصی اکانت `{account_name}` حذف شد و به حالت سراسری برگشت.")
    elif text.startswith(("http://", "https://", "socks5://", "socks4://")):
        account_pool.set_account_proxy(account_name, text)
        await state.clear()
        await safe_answer(message, f"✅ پروکسی اختصاصی اکانت `{account_name}` با موفقیت ثبت شد:\n`{text}`")
    else:
        await safe_answer(
            message,
            "⚠️ فرمت پروکسی نامعتبر است! لطفاً با `http://` یا `socks5://` ارسال کنید یا کلمه «حذف» را بفرستید."
        )
        return
