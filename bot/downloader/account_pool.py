import asyncio
import logging
import random
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Dict, Any, Tuple

from bot.config import settings

logger = logging.getLogger(__name__)

import aiohttp
import re
import json

@dataclass
class AccountSession:
    file_path: Path
    name: str
    username: Optional[str] = None
    ds_user_id: Optional[str] = None
    proxy: Optional[str] = None
    is_valid: bool = True
    is_disabled: bool = False
    consecutive_errors: int = 0
    error_reason: Optional[str] = None
    cooldown_until: float = 0.0
    total_requests: int = 0
    successful_requests: int = 0
    failed_requests: int = 0
    last_used: float = 0.0
    last_alert_time: float = 0.0
    request_timestamps: List[float] = field(default_factory=list)

    @property
    def is_cooling_down(self) -> bool:
        return time.time() < self.cooldown_until

    @property
    def remaining_cooldown(self) -> int:
        return max(0, int(self.cooldown_until - time.time()))

    @property
    def remaining_cooldown_str(self) -> str:
        secs = self.remaining_cooldown
        if secs <= 0:
            return "پایان یافته"
        mins = secs // 60
        rem_secs = secs % 60
        if mins > 0:
            return f"{mins} دقیقه و {rem_secs} ثانیه"
        return f"{rem_secs} ثانیه"

    @property
    def hourly_requests_count(self) -> int:
        cutoff = time.time() - 3600
        self.request_timestamps = [t for t in self.request_timestamps if t >= cutoff]
        return len(self.request_timestamps)

    def record_request(self):
        now = time.time()
        self.last_used = now
        self.total_requests += 1
        cutoff = now - 3600
        self.request_timestamps = [t for t in self.request_timestamps if t >= cutoff]
        self.request_timestamps.append(now)

    def get_cookies_dict(self) -> Dict[str, str]:
        """Parses Netscape cookies.txt format into a dict."""
        cookies = {}
        if not self.file_path.exists():
            return cookies
        try:
            for line in self.file_path.read_text(encoding='utf-8', errors='ignore').splitlines():
                line = line.strip()
                if not line or line.startswith('#'):
                    continue
                parts = line.split('\t')
                if len(parts) >= 7:
                    cookies[parts[5]] = parts[6]
        except Exception as e:
            logger.warning(f"Error reading cookies from {self.file_path.name}: {e}")
        return cookies


class AccountPoolManager:
    """
    Manages multiple Instagram accounts / cookies with:
    - Easy Telegram-based cookie import (.txt, json, raw text)
    - Round-robin account rotation
    - Random anti-ban human jitter delays (3 to 8s)
    - 429 rate limit detection and 30-minute cooldown
    - Automatic admin alerts on account failure / challenge
    - Fallback and health metrics
    """
    def __init__(self):
        self._accounts: List[AccountSession] = []
        self._current_index: int = 0
        self._last_global_request_time: float = 0.0
        self._lock = asyncio.Lock()
        self._bot: Optional[Any] = None
        self.reload_accounts()

    def set_bot(self, bot: Any):
        self._bot = bot

    def reload_accounts(self):
        """Scans cookies directory and initializes account sessions."""
        found_paths: List[Path] = []

        if settings.INSTAGRAM_COOKIES_PATH:
            p = Path(settings.INSTAGRAM_COOKIES_PATH)
            if p.exists() and p.stat().st_size > 0:
                found_paths.append(p)

        if settings.COOKIES_DIR.exists():
            for txt_file in sorted(settings.COOKIES_DIR.glob("*.txt")):
                if txt_file not in found_paths and txt_file.stat().st_size > 0:
                    found_paths.append(txt_file)

        existing_map = {acc.file_path.resolve(): acc for acc in self._accounts}
        new_list: List[AccountSession] = []

        for p in found_paths:
            resolved = p.resolve()
            if resolved in existing_map:
                new_list.append(existing_map[resolved])
            else:
                acc = self._parse_account(p)
                new_list.append(acc)

        self._accounts = new_list
        logger.info(f"AccountPoolManager loaded {len(self._accounts)} account cookies.")

    def _parse_account(self, p: Path) -> AccountSession:
        acc = AccountSession(file_path=p, name=p.name)
        cookies = acc.get_cookies_dict()
        acc.ds_user_id = cookies.get('ds_user_id')
        acc.is_valid = bool(cookies.get('sessionid', '').strip())

        # 1. Check for companion .proxy file
        proxy_file = p.with_suffix('.proxy')
        if not proxy_file.exists():
            proxy_file = p.parent / f"{p.name}.proxy"
        if proxy_file.exists():
            try:
                content = proxy_file.read_text(encoding='utf-8', errors='ignore').strip()
                if content:
                    acc.proxy = content
            except Exception as e:
                logger.warning(f"Error reading proxy file for {p.name}: {e}")

        # 2. Also check if cookie file itself contains `# PROXY:` or `# PROXY=`
        if not acc.proxy and p.exists():
            try:
                for line in p.read_text(encoding='utf-8', errors='ignore').splitlines()[:15]:
                    line = line.strip()
                    if line.startswith("# PROXY:") or line.startswith("# PROXY="):
                        val = line.split(":", 1)[-1] if ":" in line else line.split("=", 1)[-1]
                        if val.strip():
                            acc.proxy = val.strip()
                            break
            except Exception:
                pass

        return acc

    def set_account_proxy(self, account_name: str, proxy_url: str) -> bool:
        """Saves dedicated proxy for an account to data/cookies/{account_name}.proxy and updates session."""
        for acc in self._accounts:
            if acc.name == account_name:
                proxy_file = acc.file_path.parent / f"{acc.file_path.name}.proxy"
                proxy_file.write_text(proxy_url.strip(), encoding='utf-8')
                acc.proxy = proxy_url.strip()
                logger.info(f"Set dedicated proxy for account {acc.name}: {acc.proxy}")
                return True
        return False

    def remove_account_proxy(self, account_name: str) -> bool:
        """Removes dedicated proxy for an account."""
        for acc in self._accounts:
            if acc.name == account_name:
                acc.proxy = None
                p1 = acc.file_path.parent / f"{acc.file_path.name}.proxy"
                p2 = acc.file_path.with_suffix('.proxy')
                for p in (p1, p2):
                    if p.exists():
                        try:
                            p.unlink()
                        except Exception:
                            pass
                logger.info(f"Removed dedicated proxy for account {acc.name}")
                return True
        return False

    @property
    def total_count(self) -> int:
        return len(self._accounts)

    @property
    def healthy_count(self) -> int:
        return sum(1 for a in self._accounts if not a.is_disabled and not a.is_cooling_down and a.is_valid)

    def _sync_cookie_files_if_changed(self):
        """Reloads accounts if cookie files in COOKIES_DIR or INSTAGRAM_COOKIES_PATH changed."""
        current_files = set(p.resolve() for p in settings.COOKIES_DIR.glob("*.txt") if p.stat().st_size > 0) if settings.COOKIES_DIR.exists() else set()
        if settings.INSTAGRAM_COOKIES_PATH:
            p = Path(settings.INSTAGRAM_COOKIES_PATH)
            if p.exists() and p.stat().st_size > 0:
                current_files.add(p.resolve())
        known_files = set(a.file_path.resolve() for a in self._accounts)
        if current_files != known_files:
            self.reload_accounts()

    def has_connected_account(self) -> bool:
        """Returns True if at least one valid, non-disabled cookie account is connected (even if briefly cooling down)."""
        self._sync_cookie_files_if_changed()
        return any(a.is_valid and not a.is_disabled for a in self._accounts)

    def has_healthy_account(self) -> bool:
        """Returns True if at least one valid, non-disabled, non-cooling-down cookie account is immediately ready."""
        self._sync_cookie_files_if_changed()
        now = time.time()
        return any(a.is_valid and not a.is_disabled and a.cooldown_until <= now for a in self._accounts)

    def get_availability_status(self) -> Tuple[bool, str]:
        """
        Checks whether an Instagram cookie account is available for login-only features
        (stories, highlights, story monitor, age-restricted posts).
        Returns (is_available, status_code) where status_code is:
        'ready' | 'cooldown' | 'disabled' | 'none'
        """
        self._sync_cookie_files_if_changed()
        if not self._accounts:
            return False, "none"
        now = time.time()
        if any(a.is_valid and not a.is_disabled and a.cooldown_until <= now for a in self._accounts):
            return True, "ready"
        if any(a.is_valid and not a.is_disabled for a in self._accounts):
            return True, "cooldown"
        return False, "disabled"

    async def acquire_account(self, allow_disabled_fallback: bool = False) -> Optional[AccountSession]:
        """
        Selects next available healthy account, applies anti-ban jitter delay,
        and returns the AccountSession. Returns None if no usable account is connected.
        """
        async with self._lock:
            self._sync_cookie_files_if_changed()

            if not self._accounts:
                return None

            # Filter healthy (valid, not disabled and not cooling down) accounts
            now = time.time()
            healthy = [a for a in self._accounts if a.is_valid and not a.is_disabled and a.cooldown_until <= now]

            chosen: Optional[AccountSession] = None
            if healthy:
                idx = self._current_index % len(healthy)
                chosen = healthy[idx]
                self._current_index = (self._current_index + 1) % len(healthy)
            else:
                available = [a for a in self._accounts if a.is_valid and not a.is_disabled]
                if available:
                    chosen = min(available, key=lambda a: a.cooldown_until)
                    logger.warning(
                        f"All active accounts in cooldown. Choosing {chosen.name} (remaining: {chosen.remaining_cooldown}s)"
                    )
                elif allow_disabled_fallback:
                    chosen = min(self._accounts, key=lambda a: a.cooldown_until)
                    logger.warning("All accounts disabled/in cooldown. Using fallback account.")
                else:
                    logger.info("No active/usable Instagram cookie account available.")
                    return None

            # Apply Anti-Ban human jitter delay
            min_jitter = settings.ANTI_BAN_MIN_JITTER
            max_jitter = settings.ANTI_BAN_MAX_JITTER
            target_delay = random.uniform(min_jitter, max_jitter)

            time_since_last = now - self._last_global_request_time
            if time_since_last < target_delay:
                sleep_needed = target_delay - time_since_last
                logger.info(f"Anti-Ban Jitter: Sleeping {sleep_needed:.2f}s before Instagram request...")
                await asyncio.sleep(sleep_needed)

            self._last_global_request_time = time.time()
            chosen.record_request()
            return chosen

    def mark_success(self, account: Optional[AccountSession]):
        if account:
            account.successful_requests += 1
            account.consecutive_errors = 0

    def mark_rate_limited(self, account: Optional[AccountSession], cooldown_seconds: int = 1800):
        """Puts account on cooldown (default 30 minutes) on 429 Too Many Requests."""
        if account:
            account.failed_requests += 1
            account.cooldown_until = max(account.cooldown_until, time.time() + cooldown_seconds)
            logger.warning(
                f"Account {account.name} marked rate-limited! Cooling down for {cooldown_seconds}s "
                f"until {time.strftime('%H:%M:%S', time.localtime(account.cooldown_until))}."
            )

    def reset_cooldowns(self, account_name: Optional[str] = None) -> int:
        """Resets cooldown / rate-limit state for all accounts or a specific account."""
        count = 0
        now = time.time()
        for acc in self._accounts:
            if account_name is None or acc.name == account_name:
                if acc.cooldown_until > now:
                    acc.cooldown_until = 0.0
                    count += 1
                if acc.is_disabled and acc.error_reason and "429" in acc.error_reason:
                    acc.is_disabled = False
                    acc.error_reason = None
        logger.info(f"Reset cooldowns for {count} accounts.")
        return count

    async def mark_failed(self, account: Optional[AccountSession], reason: str = "خطای ارتباط", bot: Any = None):
        if not account:
            return
        account.failed_requests += 1
        account.consecutive_errors += 1
        critical_keywords = [
            "login_required", "checkpoint", "challenge_required", "challenge",
            "banned", "feedback_required", "login required", "please log in",
            "redirected to login", "unauthorized", "consent_required"
        ]
        is_critical = any(kw in reason.lower() for kw in critical_keywords)

        if is_critical or account.consecutive_errors >= 3:
            account.is_disabled = True
            account.error_reason = reason
            logger.error(f"Account {account.name} disabled: {reason} (consecutive: {account.consecutive_errors})")
            now = time.time()
            if now - account.last_alert_time > 300:
                account.last_alert_time = now
                target_bot = bot or self._bot
                if target_bot:
                    await self.notify_admin_account_issue(target_bot, account, reason)

    async def notify_admin_account_issue(self, bot: Any, account: AccountSession, reason: str):
        if not bot:
            return
        from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🍪 ورود به مدیریت اکانت‌ها", callback_data="admin_cookies")
        ]])
        proxy_info = account.proxy or settings.INSTAGRAM_PROXY or "پروکسی عمومی / اتصال مستقیم"
        text = (
            "🚨 **هشدار فوری: چالش امنیتی یا خرابی اکانت اینستاگرام!**\n\n"
            f"👤 نام فایل کوکی: `{account.name}`\n"
            f"🆔 نام کاربری: `@{account.username or 'نامشخص'}`\n"
            f"🌐 پروکسی فعال روی اکانت: `{proxy_info}`\n"
            f"❌ علت خطا: **{reason[:200]}**\n"
            f"⏱ زمان رخداد: `{time.strftime('%Y-%m-%d %H:%M:%S')}`\n\n"
            "⚠️ **این اکانت فوراً از چرخه درخواست‌ها خارج شد** تا فرآیند دانلود و استوری‌ها برای سایر کاربران بدون وقفه ادامه یابد.\n"
            "لطفاً جهت بررسی، جایگزینی یا تست این اکانت روی دکمه زیر کلیک فرمایید."
        )
        for admin_id in settings.admin_id_list:
            try:
                await bot.send_message(chat_id=admin_id, text=text, reply_markup=kb, parse_mode=None)
            except Exception as e:
                logger.warning(f"Failed to alert admin {admin_id}: {e}")

    def save_cookie_content(self, raw_content: str, filename_hint: Optional[str] = None) -> Tuple[bool, str, Optional[str]]:
        """Parses cookie content (Netscape .txt, JSON, or header string) and saves to data/cookies/."""
        raw = raw_content.strip()
        lines: List[str] = []

        # 1. JSON format
        if (raw.startswith('[') and raw.endswith(']')) or (raw.startswith('{') and raw.endswith('}')):
            try:
                data = json.loads(raw)
                if isinstance(data, dict):
                    data = [data]
                lines.append("# Netscape HTTP Cookie File")
                for c in data:
                    name = c.get("name") or c.get("key")
                    val = c.get("value")
                    domain = c.get("domain", ".instagram.com")
                    path = c.get("path", "/")
                    secure = "TRUE" if c.get("secure", True) else "FALSE"
                    expiry = str(int(c.get("expirationDate") or c.get("expires") or 2000000000))
                    if name and val:
                        lines.append(f"{domain}\tTRUE\t{path}\t{secure}\t{expiry}\t{name}\t{val}")
            except Exception as e:
                logger.warning(f"Failed to parse JSON cookies: {e}")

        # 2. Header key=value string
        if not lines and ';' in raw and '=' in raw and '\t' not in raw:
            lines.append("# Netscape HTTP Cookie File")
            pairs = raw.split(';')
            for pair in pairs:
                if '=' in pair:
                    k, v = pair.strip().split('=', 1)
                    if k and v:
                        lines.append(f".instagram.com\tTRUE\t/\tTRUE\t2000000000\t{k}\t{v}")

        # 3. Direct Netscape format
        if not lines:
            if '\t' in raw or 'instagram.com' in raw:
                lines.append("# Netscape HTTP Cookie File")
                for line in raw.splitlines():
                    l = line.strip()
                    if l and not l.startswith('#'):
                        lines.append(l)

        if not lines or len(lines) <= 1:
            return False, "فرمت کوکی نامعتبر است. لطفاً فایل cookies.txt استاندارد یا متن صحیح کوکی را ارسال کنید.", None

        cookies_dict = {}
        for l in lines[1:]:
            parts = l.split('\t')
            if len(parts) >= 7:
                cookies_dict[parts[5]] = parts[6]

        ds_user_id = cookies_dict.get("ds_user_id") or "acc"
        clean_hint = re.sub(r'[^a-zA-Z0-9_\-]', '', filename_hint or '') if filename_hint else ""
        if clean_hint and not clean_hint.endswith('.txt'):
            clean_hint += ".txt"

        if not clean_hint:
            clean_hint = f"cookies_{ds_user_id}.txt"

        settings.COOKIES_DIR.mkdir(parents=True, exist_ok=True)
        dest_path = settings.COOKIES_DIR / clean_hint
        dest_path.write_text("\n".join(lines), encoding="utf-8")

        self.reload_accounts()
        return True, f"کوکی با موفقیت در `{clean_hint}` ذخیره و فعال شد.", clean_hint

    async def test_account(self, account: AccountSession) -> Tuple[bool, str]:
        """
        Tests an account's cookies against Instagram's authenticated session endpoints
        AND rigorously tests whether the account is currently hit by hourly API rate limits (429).
        """
        cookies = account.get_cookies_dict()
        if not cookies:
            return False, "❌ فایل کوکی خالی است یا یافت نشد."

        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
            'Accept-Language': 'en-US,en;q=0.9',
            'Accept': '*/*',
        }
        if 'csrftoken' in cookies:
            headers['x-csrftoken'] = cookies['csrftoken']

        username = account.username or "نامشخص"
        is_logged_in = False
        active_proxy = account.proxy or settings.INSTAGRAM_PROXY

        # 1. Step 1: verify authenticated viewer session
        try:
            async with aiohttp.ClientSession(headers=headers, cookies=cookies) as sess:
                async with sess.get('https://www.instagram.com/data/shared_data/', proxy=active_proxy, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                    if resp.status == 200:
                        data = await resp.json(content_type=None)
                        viewer = data.get('config', {}).get('viewer')
                        if viewer and viewer.get('id'):
                            uname = viewer.get('username') or viewer.get('id')
                            account.username = uname
                            username = uname
                            account.ds_user_id = str(viewer.get('id'))
                            account.is_valid = True
                            is_logged_in = True
                    elif resp.status in (401, 403):
                        account.is_disabled = True
                        account.error_reason = "نشست منقضی شده (401/403)"
                        await self.mark_failed(account, reason="نشست منقضی شده یا دسترسی رد شد (HTTP 401/403)", bot=self._bot)
                        return False, f"🔴 کوکی منقضی شده یا دسترسی رد شد (HTTP {resp.status}) - نیاز به ورود مجدد"
        except Exception as e:
            logger.warning(f"Shared data check exception for {account.name}: {e}")

        # 2. Step 2: Check active API endpoint for Hourly Rate Limit (429) & Action Blocks
        headers['x-ig-app-id'] = '936619743392459'
        headers['x-asbd-id'] = '129477'
        headers['x-ig-www-claim'] = '0'
        headers['x-requested-with'] = 'XMLHttpRequest'
        if 'csrftoken' in cookies:
            headers['x-csrftoken'] = cookies['csrftoken']
        test_url = "https://www.instagram.com/api/v1/web/search/topsearch/?context=blended&query=instagram&include_reel=true"
        try:
            async with aiohttp.ClientSession(headers=headers, cookies=cookies) as sess:
                async with sess.get(test_url, proxy=active_proxy, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                    if resp.status == 200:
                        account.is_valid = True
                        account.is_disabled = False
                        account.consecutive_errors = 0
                        # Clear cooldown if active since Instagram answered OK
                        account.cooldown_until = 0.0
                        return True, f"🟢 کاملاً سالم و آزاد (لاگین @{username} معتبر و بدون هیچ محدودیت ساعتی)"
                    elif resp.status == 429:
                        account.is_valid = True
                        if not account.is_cooling_down:
                            self.mark_rate_limited(account, cooldown_seconds=1800)
                        rem = account.remaining_cooldown_str
                        return False, f"⏳ دارای محدودیت ساعتی اینستاگرام (Rate Limit 429)\nکوکی و لاگین @{username} معتبر است، اما اینستاگرام درخواست‌ها را موقتاً به دلیل سقف ساعتی محدود کرده است.\n⏱ زمان باقیمانده تا رفع محدودیت: {rem}"
                    elif resp.status in (401, 403, 302):
                        account.is_disabled = True
                        account.error_reason = "نیاز به ورود مجدد یا چالش امنیتی (Checkpoint/Challenge)"
                        await self.mark_failed(account, reason="نیاز به ورود مجدد یا چالش امنیتی (Checkpoint/Challenge)", bot=self._bot)
                        return False, "🔴 نشست منقضی یا نیازمند ورود مجدد (Challenge / Login Required)"
                    elif resp.status == 400:
                        if account.is_cooling_down:
                            return False, f"⏳ اکانت در حال استراحت (محدودیت ساعتی تا {account.remaining_cooldown_str})"
                        return False, "⚠️ خطای درخواست (HTTP 400)"
                    else:
                        if is_logged_in:
                            if account.is_cooling_down:
                                return False, f"⏳ لاگین متصل است، اما اکانت در محدودیت ساعتی است ({account.remaining_cooldown_str} مانده)"
                            return True, f"🟡 متصل به عنوان @{username} (وضعیت API: {resp.status})"
                        return False, f"⚠️ وضعیت غیرمنتظره: {resp.status}"
        except asyncio.TimeoutError:
            if account.is_cooling_down:
                return False, f"⏳ اکانت در محدودیت ساعتی است ({account.remaining_cooldown_str} مانده) - تایم‌اوت ارتباط"
            return False, "⏱ خطای تایم‌اوت در ارتباط با سرورهای اینستاگرام"
        except Exception as e:
            if account.is_cooling_down:
                return False, f"⏳ در محدودیت ساعتی ({account.remaining_cooldown_str} مانده)"
            return False, f"خطای شبکه: {str(e)[:60]}"

    def get_status_summary(self) -> Dict[str, Any]:
        """Returns statistics for the admin dashboard."""
        accounts_info = []
        for acc in self._accounts:
            accounts_info.append({
                "name": acc.name,
                "username": acc.username,
                "ds_user_id": acc.ds_user_id or "نامشخص",
                "proxy": acc.proxy or "سراسری / بدون پروکسی",
                "cooling_down": acc.is_cooling_down,
                "is_disabled": acc.is_disabled,
                "error_reason": acc.error_reason,
                "remaining_cooldown": acc.remaining_cooldown,
                "remaining_cooldown_str": acc.remaining_cooldown_str,
                "hourly_requests": acc.hourly_requests_count,
                "total_requests": acc.total_requests,
                "successful_requests": acc.successful_requests,
                "failed_requests": acc.failed_requests,
            })

        return {
            "total_accounts": len(self._accounts),
            "healthy_accounts": sum(1 for a in self._accounts if not a.is_disabled and not a.is_cooling_down),
            "cooldown_accounts": sum(1 for a in self._accounts if a.is_cooling_down),
            "disabled_accounts": sum(1 for a in self._accounts if a.is_disabled),
            "accounts": accounts_info,
        }


account_pool = AccountPoolManager()

