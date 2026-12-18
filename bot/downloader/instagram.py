import asyncio
import html as html_lib
import json
import logging
import re
import shutil
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Dict, Any, Tuple
import aiohttp
import imageio_ffmpeg
import yt_dlp
from curl_cffi import requests as curl_requests

from bot.config import settings
from bot.downloader.extractor import parse_instagram_url
from bot.downloader.audio import extract_audio_from_video
from bot.downloader.account_pool import account_pool, AccountSession

logger = logging.getLogger(__name__)

_SHORTCODE_ALPHABET = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_'
_IG_WEB_APP_ID = '936619743392459'
_IG_ASBD_ID = '359341'
_LOGGED_OUT_POST_DOC_ID = '27130156389949648'
_HIGHLIGHTS_TRAY_DOC_ID = '8198469583554901'
_SJS_RE = re.compile(r'<script\b[^>]+\bdata-sjs>(\{.+?\})</script>')


def _find_key_recursive(obj: Any, target_key: str):
    """Yields all values for target_key anywhere inside nested dict/list JSON structures."""
    if isinstance(obj, dict):
        if target_key in obj:
            yield obj[target_key]
        for v in obj.values():
            yield from _find_key_recursive(v, target_key)
    elif isinstance(obj, list):
        for item in obj:
            yield from _find_key_recursive(item, target_key)


def _extract_reels_from_sjs(html_text: str) -> List[Dict[str, Any]]:
    """
    Extracts story / highlight reel dicts from Instagram's SSR <script data-sjs> blocks.
    Handles both xdt_api__v1__feed__reels_media (stories) and
    xdt_api__v1__feed__reels_media__connection (highlights).
    """
    reels: List[Dict[str, Any]] = []
    if not html_text:
        return reels
    for blk in _SJS_RE.findall(html_text):
        if "reels_media" not in blk:
            continue
        try:
            parsed = json.loads(blk)
        except Exception:
            continue

        for val in _find_key_recursive(parsed, "xdt_api__v1__feed__reels_media"):
            if isinstance(val, dict):
                rm_list = val.get("reels_media")
                if isinstance(rm_list, list):
                    for r in rm_list:
                        if isinstance(r, dict):
                            reels.append(r)

        for conn in _find_key_recursive(parsed, "xdt_api__v1__feed__reels_media__connection"):
            if isinstance(conn, dict):
                edges = conn.get("edges")
                if isinstance(edges, list):
                    for edge in edges:
                        node = edge.get("node") if isinstance(edge, dict) else None
                        if isinstance(node, dict):
                            reels.append(node)
    return reels

NO_ACCOUNT_STORIES_MSG = (
    "در حال حاضر اکانت اینستاگرام فعالی برای بخش استوری و هایلایت به ربات متصل نیست.\n\n"
    "💡 بخش‌های دانلود **ریلز، پست (عکس و ویدیو)، آلبوم و عکس پروفایل** بدون نیاز به اکانت و کاملاً فعال هستند!"
)

LOGIN_GATED_POST_MSG = (
    "این پست یا ریلز دارای محدودیت دسترسی (پیج خصوصی یا محدودیت سنی) است و بدون ورود به حساب اینستاگرام قابل دانلود نیست."
)


def _shortcode_to_media_id(shortcode: str) -> Optional[str]:
    """Converts an Instagram base64-like shortcode to its numeric media_id."""
    if not shortcode:
        return None
    code = shortcode
    if len(code) > 28:
        code = code[:-28]
    try:
        media_id = 0
        for char in code:
            media_id = media_id * 64 + _SHORTCODE_ALPHABET.index(char)
        return str(media_id)
    except ValueError:
        return None


def _extract_context_json(raw_html: str) -> Optional[Dict[str, Any]]:
    """Safely extracts and parses Instagram's embedded contextJSON payload."""
    if not raw_html:
        return None
    idx = raw_html.find('"contextJSON"')
    if idx == -1:
        return None
    colon = raw_html.find(':', idx)
    if colon == -1:
        return None
    pos = colon + 1
    n = len(raw_html)
    while pos < n and raw_html[pos].isspace():
        pos += 1
    if pos >= n:
        return None
    try:
        dec = json.JSONDecoder()
        raw_str, _ = dec.raw_decode(raw_html, pos)
        if isinstance(raw_str, str):
            return json.loads(raw_str)
        if isinstance(raw_str, dict):
            return raw_str
    except Exception as e:
        logger.debug(f"Failed to parse contextJSON: {e}")
    return None


def _format_compact_number(num: Optional[int]) -> Optional[str]:
    """Formats large counts cleanly for Persian profile captions (e.g. 12.4K, 3.2M)."""
    if num is None:
        return None
    try:
        val = int(num)
    except (TypeError, ValueError):
        return None
    if val >= 1_000_000:
        return f"{val / 1_000_000:.1f}M"
    if val >= 10_000:
        return f"{val / 1_000:.1f}K"
    return f"{val:,}"


def _pick_best_video(video_versions: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Selects the highest-resolution video version from Instagram's video_versions list."""
    valid = [v for v in (video_versions or []) if isinstance(v, dict) and v.get('url')]
    if not valid:
        return None
    if any(v.get('width') and v.get('height') for v in valid):
        return max(valid, key=lambda v: (int(v.get('width') or 0) * int(v.get('height') or 0)))
    # Instagram orders type 101 (HD) before 102/103 (SD); prefer 101 if present
    for v in valid:
        if v.get('type') == 101:
            return v
    return valid[0]


def _pick_best_image(candidates: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Selects the highest-resolution image candidate from image_versions2.candidates."""
    valid = [c for c in (candidates or []) if isinstance(c, dict) and c.get('url')]
    if not valid:
        return None
    # If dimensions are available, pick largest area; otherwise Instagram puts best first
    if any(c.get('width') and c.get('height') for c in valid):
        return max(valid, key=lambda c: (int(c.get('width') or 0) * int(c.get('height') or 0)))
    return valid[0]


@dataclass
class DownloadedMedia:
    media_type: str  # 'video', 'photo', 'audio'
    file_path: Path
    file_name: str
    file_size: int
    caption: Optional[str] = None
    width: Optional[int] = None
    height: Optional[int] = None
    duration: Optional[int] = None
    thumbnail_path: Optional[Path] = None
    audio_path: Optional[Path] = None  # extracted mp3 path for video
    title: Optional[str] = None        # optional track title (e.g. Spotify)
    performer: Optional[str] = None    # optional artist/performer (e.g. Spotify)


@dataclass
class DownloadResult:
    success: bool
    content_type: str  # 'reel', 'post', 'carousel', 'profile', 'story', 'highlight'
    shortcode: Optional[str]
    caption: Optional[str]
    items: List[DownloadedMedia] = field(default_factory=list)
    error_message: Optional[str] = None
    temp_dir: Optional[Path] = None
    non_retryable: bool = False  # If True, queue worker will not waste retries

    def cleanup(self):
        """Clean up downloaded temporary directory and files."""
        if self.temp_dir and self.temp_dir.exists():
            try:
                shutil.rmtree(self.temp_dir, ignore_errors=True)
            except Exception:
                pass


class InstagramDownloader:
    """
    Cookieless-First Instagram Downloader:
    - Reels, Posts (video/photo), Carousels, Profile Avatars:
        100% cookieless via curl_cffi logged-out GraphQL + cookieless yt-dlp + public Embed.
        Never touches or burns account_pool unless a post is explicitly age/login gated AND an account is connected.
    - Stories, Highlights, Story Monitor:
        Checks account_pool availability first; uses connected cookie account if present,
        otherwise returns a clear non-retryable notice without crashing or wasting quota.
    """

    def __init__(self):
        self.ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
        self._anon_lsd: Optional[str] = None
        self._anon_csrf: Optional[str] = None
        self._anon_token_ts: float = 0.0
        self._anon_token_ttl: float = 1200.0  # Refresh anonymous LSD token every 20 mins

    def _get_proxies_dict(self, proxy_url: Optional[str] = None) -> Optional[Dict[str, str]]:
        p = proxy_url or settings.INSTAGRAM_PROXY
        if p:
            return {"http": p, "https": p}
        return None

    def _get_cookie_file(self) -> Optional[Path]:
        if settings.INSTAGRAM_COOKIES_PATH:
            p = Path(settings.INSTAGRAM_COOKIES_PATH)
            if p.exists() and p.stat().st_size > 0:
                return p
        if settings.COOKIES_DIR.exists():
            txt_files = sorted(settings.COOKIES_DIR.glob("*.txt"))
            if txt_files:
                return txt_files[0]
        return None

    def _load_cookies_dict(self, cookie_file: Optional[Path] = None) -> Dict[str, str]:
        p = cookie_file or self._get_cookie_file()
        cookies = {}
        if p and p.exists():
            try:
                for line in p.read_text(encoding='utf-8', errors='ignore').splitlines():
                    line = line.strip()
                    if not line or line.startswith('#'):
                        continue
                    parts = line.split('\t')
                    if len(parts) >= 7:
                        cookies[parts[5]] = parts[6]
            except Exception:
                pass
        return cookies

    def _get_ydl_opts(
        self,
        output_dir: Path,
        account: Optional[AccountSession] = None,
        use_cookies: bool = False
    ) -> Dict[str, Any]:
        opts: Dict[str, Any] = {
            'outtmpl': str(output_dir / '%(id)s_%(autonumber)s.%(ext)s'),
            'ffmpeg_location': self.ffmpeg_exe,
            'format': 'best',
            'quiet': True,
            'no_warnings': True,
            'ignoreerrors': False,  # Must be False so ExtractorError is raised for photo posts
            'noplaylist': False,  # Allow playlists for carousel posts
            'writethumbnail': False,  # Disabled: thumbnails pollute media detection logic
            'retries': 2,
            'socket_timeout': 30,
        }

        if use_cookies:
            cookie_path = account.file_path if account else self._get_cookie_file()
            if cookie_path and cookie_path.exists():
                opts['cookiefile'] = str(cookie_path)
            opts['http_headers'] = {
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36',
                'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
                'Accept-Language': 'en-US,en;q=0.9',
            }

        active_proxy = (account.proxy if account else None) or settings.INSTAGRAM_PROXY
        if active_proxy:
            opts['proxy'] = active_proxy

        return opts

    # ------------------------------------------------------------------
    # SHARE URL RESOLUTION (Cookieless)
    # ------------------------------------------------------------------
    def _resolve_share_url_sync(self, url: str) -> str:
        """Follows redirects on Instagram /share/... links without any login/cookies."""
        try:
            with curl_requests.Session(impersonate="chrome") as sess:
                resp = sess.get(
                    url,
                    allow_redirects=True,
                    proxies=self._get_proxies_dict(),
                    timeout=15
                )
                final_url = str(resp.url or url)
                if "instagram.com" in final_url and "/accounts/login" not in final_url:
                    return final_url
                # If redirected to login with ?next=..., recover the canonical target URL!
                if "next=" in final_url:
                    from urllib.parse import urlparse, parse_qs, unquote
                    qs = parse_qs(urlparse(final_url).query)
                    nxt = qs.get("next", [None])[0]
                    if nxt:
                        nxt_clean = unquote(nxt)
                        if nxt_clean.startswith("/"):
                            return f"https://www.instagram.com{nxt_clean}"
                        if "instagram.com" in nxt_clean:
                            return nxt_clean
        except Exception as e:
            logger.warning(f"Failed to resolve share URL {url}: {e}")
        return url

    async def resolve_share_url(self, url: str) -> str:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, lambda: self._resolve_share_url_sync(url))

    # ------------------------------------------------------------------
    # MAIN ENTRY POINT
    # ------------------------------------------------------------------
    async def download(self, url: str, target_story_ids: Optional[List[str]] = None) -> DownloadResult:
        """Main entry point to download any supported media (Instagram, Spotify, TikTok, Pinterest, SoundCloud, Reddit)."""
        # Route internal inline music catalog selections
        if url and url.startswith("music:") and url[6:].isdigit():
            from bot.downloader.spotify import spotify_downloader
            return await spotify_downloader.download_catalog_track(url[6:])

        # Route Spotify links directly to the cookieless SpotifyDownloader
        from bot.downloader.spotify import parse_spotify_url, spotify_downloader
        sp_type, _ = parse_spotify_url(url)
        if sp_type != 'unknown':
            return await spotify_downloader.download(url)

        # Route TikTok, Pinterest, SoundCloud, and Reddit links to their cookieless downloaders
        from bot.downloader.platforms import (
            parse_tiktok_url, tiktok_downloader,
            parse_pinterest_url, pinterest_downloader,
            parse_soundcloud_url, soundcloud_downloader,
            parse_reddit_url, reddit_downloader,
        )
        if parse_tiktok_url(url)[0] != 'unknown':
            return await tiktok_downloader.download(url)
        if parse_pinterest_url(url)[0] != 'unknown':
            return await pinterest_downloader.download(url)
        if parse_soundcloud_url(url)[0] != 'unknown':
            return await soundcloud_downloader.download(url)
        if parse_reddit_url(url)[0] != 'unknown':
            return await reddit_downloader.download(url)

        content_type, shortcode = parse_instagram_url(url)

        # Resolve modern Instagram /share/... links anonymously first
        if content_type == 'share':
            resolved_url = await self.resolve_share_url(url)
            if resolved_url and resolved_url != url:
                logger.info(f"Resolved share URL: {url} -> {resolved_url}")
                url = resolved_url
                content_type, shortcode = parse_instagram_url(url)

        # Profile avatar (cookieless-first via public Embed, optional cookie fallback)
        if content_type == 'profile' and shortcode:
            return await self._download_profile_avatar(shortcode, url)

        # User stories (requires connected cookie account)
        if content_type == 'story' and shortcode:
            m_story = re.match(r'^(.+)_(\d{6,})$', shortcode)
            if m_story:
                u_part, s_id = m_story.groups()
                return await self.download_user_stories(u_part, target_story_ids=[s_id])
            return await self.download_user_stories(shortcode, target_story_ids=target_story_ids)

        # Highlight (requires connected cookie account)
        if content_type == 'highlight' and shortcode:
            return await self.download_highlight(shortcode)

        # Posts, Reels, IGTV, Carousels -> COOKIELESS-FIRST pipeline
        job_id = uuid.uuid4().hex[:10]
        temp_dir = settings.DOWNLOADS_DIR / f"job_{job_id}"
        temp_dir.mkdir(parents=True, exist_ok=True)

        is_login_gated = False

        # ── Tier 1: Cookieless Direct GraphQL via curl_cffi (fastest, handles video + photo + mixed carousel!) ──
        if shortcode:
            gql_res, gated = await self._download_via_cookieless_graphql(
                shortcode=shortcode,
                url=url,
                temp_dir=temp_dir,
                content_type=content_type
            )
            if gql_res and gql_res.success:
                return gql_res
            if gated:
                is_login_gated = True

        # ── Tier 2: Cookieless yt-dlp (uses curl_cffi impersonation without any cookies) ──
        if not is_login_gated:
            ydl_res, ydl_gated = await self._download_via_ytdlp(
                url=url,
                temp_dir=temp_dir,
                content_type=content_type,
                shortcode=shortcode,
                account=None,
                use_cookies=False
            )
            if ydl_res and ydl_res.success:
                return ydl_res
            if ydl_gated:
                is_login_gated = True

        # ── Tier 3: Cookieless Public Embed Page (/p/{shortcode}/embed/captioned/) ──
        if shortcode and not is_login_gated:
            embed_res = await self._download_post_via_embed(
                shortcode=shortcode,
                temp_dir=temp_dir,
                content_type=content_type
            )
            if embed_res and embed_res.success:
                return embed_res

        # ── Tier 4: Optional Authenticated Fallback ONLY if an active cookie account is connected ──
        # Useful for age-restricted (18+) posts or login-gated content when admin has connected cookies
        if account_pool.has_connected_account():
            logger.info(
                f"Cookieless methods could not fetch {shortcode or url} "
                f"(gated={is_login_gated}). Trying connected cookie account fallback..."
            )
            auth_res = await self._download_post_with_account(
                url=url,
                shortcode=shortcode,
                temp_dir=temp_dir,
                content_type=content_type
            )
            if auth_res and auth_res.success:
                return auth_res

        if is_login_gated:
            return DownloadResult(
                success=False,
                content_type=content_type,
                shortcode=shortcode,
                caption=None,
                error_message=LOGIN_GATED_POST_MSG,
                temp_dir=temp_dir,
                non_retryable=True
            )

        return DownloadResult(
            success=False,
            content_type=content_type,
            shortcode=shortcode,
            caption=None,
            error_message="دریافت محتوا ناموفق بود. ممکن است پیج خصوصی باشد، پست حذف شده باشد یا لینک نامعتبر باشد.",
            temp_dir=temp_dir,
            non_retryable=False
        )

    # ------------------------------------------------------------------
    # TIER 1: COOKIELESS GRAPHQL (curl_cffi)
    # ------------------------------------------------------------------
    def _ensure_anon_tokens_sync(self, sess: curl_requests.Session, force: bool = False) -> Tuple[str, str]:
        """Fetches/caches Instagram logged-out LSD & CSRF tokens without any account."""
        now = time.time()
        if not force and self._anon_lsd and (now - self._anon_token_ts) < self._anon_token_ttl:
            return self._anon_lsd, (self._anon_csrf or '')

        try:
            home = sess.get(
                'https://www.instagram.com/',
                proxies=self._get_proxies_dict(),
                timeout=15
            )
            text = home.text or ""
            m = re.search(r'\["LSD",\[\],\{"token":"([^"]+)"', text)
            if not m:
                m = re.search(r'"l":"([^"]+)"', text)
            if m:
                self._anon_lsd = m.group(1)
            csrf = sess.cookies.get('csrftoken') or ''
            if csrf:
                self._anon_csrf = csrf
            self._anon_token_ts = now
        except Exception as e:
            logger.debug(f"Error fetching anonymous Instagram LSD token: {e}")

        return (self._anon_lsd or ''), (self._anon_csrf or '')

    def _fetch_post_graphql_sync(self, shortcode: str, url: str) -> Tuple[Optional[Dict[str, Any]], bool]:
        """
        Queries Instagram's logged-out GraphQL endpoint via curl_cffi Chrome TLS impersonation.
        Returns (product_info_dict, is_login_gated).
        """
        media_id = _shortcode_to_media_id(shortcode)
        if not media_id:
            return None, False

        proxies = self._get_proxies_dict()
        with curl_requests.Session(impersonate="chrome") as sess:
            lsd, csrf = self._ensure_anon_tokens_sync(sess, force=False)
            if not lsd:
                lsd, csrf = self._ensure_anon_tokens_sync(sess, force=True)

            # Quick ruling check also sets fresh csrftoken if needed & detects age/login restriction
            is_gated = False
            try:
                ruling_resp = sess.get(
                    f'https://www.instagram.com/api/v1/web/get_ruling_for_content/?content_type=MEDIA&target_id={media_id}',
                    headers={
                        'X-IG-App-ID': _IG_WEB_APP_ID,
                        'X-ASBD-ID': _IG_ASBD_ID,
                        'X-IG-WWW-Claim': '0',
                        'Origin': 'https://www.instagram.com',
                        'Accept': '*/*',
                    },
                    proxies=proxies,
                    timeout=12
                )
                if ruling_resp.status_code == 200:
                    ruling_json = ruling_resp.json()
                    title = str(ruling_json.get('title') or '')
                    desc = str(ruling_json.get('description') or '')
                    if 'restricted' in (title + desc).lower() or 'age' in (title + desc).lower():
                        is_gated = True
                new_csrf = sess.cookies.get('csrftoken')
                if new_csrf:
                    csrf = new_csrf
                    self._anon_csrf = new_csrf
            except Exception:
                pass

            for attempt in range(2):
                try:
                    gql_resp = sess.post(
                        'https://www.instagram.com/api/graphql',
                        headers={
                            'X-IG-App-ID': _IG_WEB_APP_ID,
                            'X-ASBD-ID': _IG_ASBD_ID,
                            'X-IG-WWW-Claim': '0',
                            'X-FB-Friendly-Name': 'PolarisLoggedOutDesktopWWWPostRootContentQuery',
                            'X-CSRFToken': csrf,
                            'X-FB-LSD': lsd,
                            'X-Requested-With': 'XMLHttpRequest',
                            'Origin': 'https://www.instagram.com',
                            'Referer': url if 'instagram.com' in url else f'https://www.instagram.com/p/{shortcode}/',
                            'Accept': '*/*',
                        },
                        data={
                            'lsd': lsd,
                            'fb_api_caller_class': 'RelayModern',
                            'fb_api_req_friendly_name': 'PolarisLoggedOutDesktopWWWPostRootContentQuery',
                            'server_timestamps': 'true',
                            'variables': json.dumps({'media_id': media_id}, separators=(',', ':')),
                            'doc_id': _LOGGED_OUT_POST_DOC_ID,
                        },
                        proxies=proxies,
                        timeout=18
                    )
                    if gql_resp.status_code == 200:
                        data = gql_resp.json()
                        media_node = (data.get('data') or {}).get('xig_polaris_media')
                        if isinstance(media_node, dict):
                            pinfo = media_node.get('if_not_gated_logged_out')
                            if isinstance(pinfo, dict) and pinfo:
                                return pinfo, False
                            # GraphQL explicitly returned null for if_not_gated_logged_out -> gated/private/deleted
                            if len(shortcode) > 28:
                                is_gated = True
                            return None, is_gated
                    elif gql_resp.status_code in (400, 403) and attempt == 0:
                        # Refresh LSD token once and retry
                        lsd, csrf = self._ensure_anon_tokens_sync(sess, force=True)
                        continue
                except Exception as e:
                    logger.debug(f"Cookieless GraphQL attempt {attempt + 1} error for {shortcode}: {e}")
                    if attempt == 0:
                        lsd, csrf = self._ensure_anon_tokens_sync(sess, force=True)

        return None, is_gated

    def _download_bytes_sync(self, media_url: str, referer: str = 'https://www.instagram.com/') -> Optional[bytes]:
        try:
            with curl_requests.Session(impersonate="chrome") as sess:
                resp = sess.get(
                    media_url,
                    headers={'Referer': referer},
                    proxies=self._get_proxies_dict(),
                    timeout=60
                )
                if resp.status_code == 200 and resp.content:
                    return resp.content
        except Exception as e:
            logger.warning(f"Failed downloading media bytes from CDN: {e}")
        return None

    async def _download_via_cookieless_graphql(
        self,
        shortcode: str,
        url: str,
        temp_dir: Path,
        content_type: str
    ) -> Tuple[Optional[DownloadResult], bool]:
        """Downloads reels, video posts, photo posts, and carousels without any account/cookie."""
        loop = asyncio.get_running_loop()
        try:
            pinfo, is_gated = await loop.run_in_executor(
                None, lambda: self._fetch_post_graphql_sync(shortcode, url)
            )
        except Exception as e:
            logger.warning(f"Cookieless GraphQL exception for {shortcode}: {e}")
            return None, False

        if not pinfo:
            return None, is_gated

        caption = ((pinfo.get('caption') or {}).get('text') or '').strip()
        carousel = pinfo.get('carousel_media') or []

        media_entries: List[Dict[str, Any]] = []
        if carousel:
            for slide in carousel:
                if not isinstance(slide, dict):
                    continue
                best_vid = _pick_best_video(slide.get('video_versions') or [])
                if best_vid:
                    media_entries.append({
                        'type': 'video',
                        'url': best_vid['url'],
                        'width': best_vid.get('width'),
                        'height': best_vid.get('height'),
                        'duration': slide.get('video_duration'),
                    })
                else:
                    best_img = _pick_best_image((slide.get('image_versions2') or {}).get('candidates') or [])
                    if best_img:
                        media_entries.append({
                            'type': 'photo',
                            'url': best_img['url'],
                            'width': best_img.get('width'),
                            'height': best_img.get('height'),
                        })
        else:
            best_vid = _pick_best_video(pinfo.get('video_versions') or [])
            if best_vid:
                media_entries.append({
                    'type': 'video',
                    'url': best_vid['url'],
                    'width': best_vid.get('width'),
                    'height': best_vid.get('height'),
                    'duration': pinfo.get('video_duration'),
                })
            else:
                best_img = _pick_best_image((pinfo.get('image_versions2') or {}).get('candidates') or [])
                if best_img:
                    media_entries.append({
                        'type': 'photo',
                        'url': best_img['url'],
                        'width': best_img.get('width'),
                        'height': best_img.get('height'),
                    })

        if not media_entries:
            return None, is_gated

        downloaded_items: List[DownloadedMedia] = []
        for idx, entry in enumerate(media_entries):
            m_type = entry['type']
            m_url = entry['url']
            raw_bytes = await loop.run_in_executor(None, lambda u=m_url: self._download_bytes_sync(u))
            if not raw_bytes or len(raw_bytes) < 1000:
                continue

            ext = '.mp4' if m_type == 'video' else '.jpg'
            fname = f"ig_{shortcode}_{idx + 1}{ext}"
            fpath = temp_dir / fname
            fpath.write_bytes(raw_bytes)

            mp3_path = None
            # Extract MP3 automatically for single videos so audio button/both mode works seamlessly
            if m_type == 'video' and len(media_entries) == 1:
                mp3_path = await extract_audio_from_video(fpath)

            dur_raw = entry.get('duration')
            dur_int = int(round(float(dur_raw))) if dur_raw is not None else None

            downloaded_items.append(DownloadedMedia(
                media_type=m_type,
                file_path=fpath,
                file_name=fname,
                file_size=len(raw_bytes),
                caption=caption[:1000] if caption else None,
                width=int(entry['width']) if entry.get('width') else None,
                height=int(entry['height']) if entry.get('height') else None,
                duration=dur_int,
                audio_path=mp3_path
            ))

        if not downloaded_items:
            return None, False

        final_type = 'carousel' if len(downloaded_items) > 1 else (
            content_type if content_type in ('reel', 'post', 'tv') else (
                'video' if downloaded_items[0].media_type == 'video' else 'photo'
            )
        )
        logger.info(f"Cookieless GraphQL SUCCESS for {shortcode}: {len(downloaded_items)} item(s) ({final_type})")
        return DownloadResult(
            success=True,
            content_type=final_type,
            shortcode=shortcode,
            caption=caption[:1000] if caption else None,
            items=downloaded_items,
            temp_dir=temp_dir
        ), False

    # ------------------------------------------------------------------
    # TIER 2: YT-DLP (Cookieless by default; optional cookies for fallback)
    # ------------------------------------------------------------------
    async def _download_via_ytdlp(
        self,
        url: str,
        temp_dir: Path,
        content_type: str,
        shortcode: Optional[str],
        account: Optional[AccountSession] = None,
        use_cookies: bool = False
    ) -> Tuple[Optional[DownloadResult], bool]:
        loop = asyncio.get_running_loop()
        ydl_opts = self._get_ydl_opts(temp_dir, account=account, use_cookies=use_cookies)
        is_gated = False

        try:
            info = await loop.run_in_executor(None, lambda: self._extract_info(url, ydl_opts))
            if info:
                res = await self._process_extracted_info(info, temp_dir, content_type, shortcode)
                if res.success:
                    logger.info(f"yt-dlp ({'auth' if use_cookies else 'cookieless'}) SUCCESS for {shortcode or url}")
                    return res, False
        except Exception as e:
            err_lower = str(e).lower()
            if any(k in err_lower for k in ("restricted video", "login required", "registered users", "18 years", "private")):
                is_gated = True
            logger.debug(f"yt-dlp ({'auth' if use_cookies else 'cookieless'}) failed for {shortcode or url}: {e}")

        return None, is_gated

    # ------------------------------------------------------------------
    # TIER 3: COOKIELESS EMBED FALLBACK (/p/{shortcode}/embed/captioned/)
    # ------------------------------------------------------------------
    def _fetch_post_embed_sync(self, shortcode: str) -> Tuple[str, List[Tuple[str, str]]]:
        """Extracts caption and (media_type, url) tuples from Instagram's public embed page without login."""
        caption = ""
        entries: List[Tuple[str, str]] = []
        try:
            with curl_requests.Session(impersonate="chrome") as sess:
                resp = sess.get(
                    f"https://www.instagram.com/p/{shortcode}/embed/captioned/",
                    proxies=self._get_proxies_dict(),
                    timeout=18
                )
                if resp.status_code != 200:
                    return "", []
                raw_html = resp.text or ""

                # 1. Try structured contextJSON first
                ctx_root = _extract_context_json(raw_html)
                if ctx_root:
                    ctx = ctx_root.get('context') or {}
                    gql_media = ctx.get('gql_data', {}).get('shortcode_media') if isinstance(ctx.get('gql_data'), dict) else None
                    if isinstance(gql_media, dict):
                        cap_edges = (gql_media.get('edge_media_to_caption') or {}).get('edges') or []
                        if cap_edges:
                            caption = (cap_edges[0].get('node') or {}).get('text') or ""
                        sidecar = (gql_media.get('edge_sidecar_to_children') or {}).get('edges') or []
                        if sidecar:
                            for edge in sidecar:
                                node = edge.get('node') or {}
                                if node.get('is_video') and node.get('video_url'):
                                    entries.append(('video', node['video_url']))
                                elif node.get('display_url'):
                                    entries.append(('photo', node['display_url']))
                        else:
                            if gql_media.get('is_video') and gql_media.get('video_url'):
                                entries.append(('video', gql_media['video_url']))
                            elif gql_media.get('display_url'):
                                entries.append(('photo', gql_media['display_url']))

                # 2. Fallback to HTML image scraping if contextJSON didn't have media
                if not entries:
                    unescaped = html_lib.unescape(raw_html)
                    if not caption:
                        cap_match = re.search(r'class="[^"]*Caption[^"]*"[^>]*>(.*?)</div>', unescaped, re.DOTALL | re.IGNORECASE)
                        if cap_match:
                            caption = re.sub(r'<[^>]+>', ' ', cap_match.group(1)).strip()

                    seen = set()
                    main_img = re.search(r'class="EmbeddedMediaImage"[^>]*src="([^"]+)"', unescaped)
                    if main_img:
                        u = main_img.group(1).replace('&amp;', '&').replace('\\u0026', '&').replace('\\/', '/')
                        seen.add(u)
                        entries.append(('photo', u))

                    for tag in re.findall(r'<img[^>]+>', unescaped):
                        src_m = re.search(r'src="([^"]+)"', tag)
                        if src_m:
                            u = src_m.group(1).replace('&amp;', '&').replace('\\u0026', '&').replace('\\/', '/')
                            if 'scontent' in u and 't51.2885-19' not in u and u not in seen:
                                seen.add(u)
                                entries.append(('photo', u))
        except Exception as e:
            logger.debug(f"Embed page extraction error for {shortcode}: {e}")

        return caption, entries

    async def _download_post_via_embed(
        self,
        shortcode: str,
        temp_dir: Path,
        content_type: str = 'post'
    ) -> Optional[DownloadResult]:
        loop = asyncio.get_running_loop()
        caption, entries = await loop.run_in_executor(None, lambda: self._fetch_post_embed_sync(shortcode))
        if not entries:
            return None

        downloaded_items: List[DownloadedMedia] = []
        for idx, (m_type, m_url) in enumerate(entries[:10]):
            raw_bytes = await loop.run_in_executor(None, lambda u=m_url: self._download_bytes_sync(u))
            if not raw_bytes or len(raw_bytes) < 5000:
                continue
            ext = '.mp4' if m_type == 'video' else '.jpg'
            fname = f"embed_{shortcode}_{idx + 1}{ext}"
            fpath = temp_dir / fname
            fpath.write_bytes(raw_bytes)
            mp3_path = await extract_audio_from_video(fpath) if (m_type == 'video' and len(entries) == 1) else None
            downloaded_items.append(DownloadedMedia(
                media_type=m_type,
                file_path=fpath,
                file_name=fname,
                file_size=len(raw_bytes),
                caption=caption[:1000] if caption else None,
                audio_path=mp3_path
            ))

        if not downloaded_items:
            return None

        logger.info(f"Cookieless Embed SUCCESS for {shortcode}: {len(downloaded_items)} item(s)")
        final_type = 'carousel' if len(downloaded_items) > 1 else (
            'video' if downloaded_items[0].media_type == 'video' else 'photo'
        )
        return DownloadResult(
            success=True,
            content_type=final_type,
            shortcode=shortcode,
            caption=caption[:1000] if caption else None,
            items=downloaded_items,
            temp_dir=temp_dir
        )

    # ------------------------------------------------------------------
    # TIER 4: OPTIONAL AUTHENTICATED POST FALLBACK (ONLY IF CONNECTED)
    # ------------------------------------------------------------------
    async def _download_post_with_account(
        self,
        url: str,
        shortcode: Optional[str],
        temp_dir: Path,
        content_type: str
    ) -> Optional[DownloadResult]:
        """Used ONLY when cookieless tiers fail on gated/restricted posts AND a cookie account is connected."""
        account = await account_pool.acquire_account()
        if not account:
            return None

        cookies = account.get_cookies_dict()
        active_proxy = account.proxy or settings.INSTAGRAM_PROXY

        # 1. Try Official Web Media Info API with connected cookies
        if shortcode:
            media_id = _shortcode_to_media_id(shortcode)
            if media_id and cookies:
                headers = {
                    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36',
                    'x-ig-app-id': _IG_WEB_APP_ID,
                    'x-asbd-id': '129477',
                    'x-csrftoken': cookies.get('csrftoken', 'missing'),
                    'Referer': f'https://www.instagram.com/p/{shortcode}/',
                    'Origin': 'https://www.instagram.com',
                }
                try:
                    api_url = f"https://www.instagram.com/api/v1/media/{media_id}/info/"
                    async with aiohttp.ClientSession(cookies=cookies, headers=headers) as sess:
                        async with sess.get(api_url, proxy=active_proxy, timeout=aiohttp.ClientTimeout(total=20)) as resp:
                            if resp.status == 200:
                                data = await resp.json()
                                items_data = data.get('items', [])
                                if items_data:
                                    item = items_data[0]
                                    caption = item.get('caption', {}).get('text') if item.get('caption') else ''
                                    carousel = item.get('carousel_media', [])

                                    media_entries = []
                                    if carousel:
                                        for c in carousel:
                                            bv = _pick_best_video(c.get('video_versions') or [])
                                            if bv:
                                                media_entries.append(('video', bv['url']))
                                            else:
                                                bi = _pick_best_image((c.get('image_versions2') or {}).get('candidates') or [])
                                                if bi:
                                                    media_entries.append(('photo', bi['url']))
                                    else:
                                        bv = _pick_best_video(item.get('video_versions') or [])
                                        if bv:
                                            media_entries.append(('video', bv['url']))
                                        else:
                                            bi = _pick_best_image((item.get('image_versions2') or {}).get('candidates') or [])
                                            if bi:
                                                media_entries.append(('photo', bi['url']))

                                    if media_entries:
                                        downloaded_items: List[DownloadedMedia] = []
                                        for idx, (m_type, m_url) in enumerate(media_entries):
                                            async with sess.get(m_url, proxy=active_proxy, timeout=aiohttp.ClientTimeout(total=60)) as m_resp:
                                                if m_resp.status == 200:
                                                    m_data = await m_resp.read()
                                                    ext = '.mp4' if m_type == 'video' else '.jpg'
                                                    fname = f"post_{shortcode}_{idx}{ext}"
                                                    fpath = temp_dir / fname
                                                    fpath.write_bytes(m_data)
                                                    mp3_path = await extract_audio_from_video(fpath) if (m_type == 'video' and len(media_entries) == 1) else None
                                                    downloaded_items.append(DownloadedMedia(
                                                        media_type=m_type,
                                                        file_path=fpath,
                                                        file_name=fname,
                                                        file_size=len(m_data),
                                                        caption=caption[:1000] if caption else None,
                                                        audio_path=mp3_path
                                                    ))
                                        if downloaded_items:
                                            account_pool.mark_success(account)
                                            final_type = 'carousel' if len(downloaded_items) > 1 else ('video' if downloaded_items[0].media_type == 'video' else 'photo')
                                            return DownloadResult(
                                                success=True, content_type=final_type, shortcode=shortcode,
                                                caption=caption[:1000] if caption else None,
                                                items=downloaded_items, temp_dir=temp_dir
                                            )
                            elif resp.status == 429:
                                account_pool.mark_rate_limited(account)
                                return None
                            elif resp.status in (401, 403):
                                await account_pool.mark_failed(account, reason=f"login_required (HTTP {resp.status})")
                                return None
                except Exception as e:
                    logger.warning(f"Authenticated media API fallback error for {shortcode}: {e}")

        # 2. Try yt-dlp with cookies as last resort
        res, _ = await self._download_via_ytdlp(
            url=url,
            temp_dir=temp_dir,
            content_type=content_type,
            shortcode=shortcode,
            account=account,
            use_cookies=True
        )
        if res and res.success:
            account_pool.mark_success(account)
            return res

        return None

    # Keep backwards-compatible method name if anything external calls it
    async def _download_post_photos(
        self,
        shortcode: str,
        temp_dir: Path,
        content_type: str = 'post'
    ) -> DownloadResult:
        gql_res, _ = await self._download_via_cookieless_graphql(
            shortcode=shortcode,
            url=f"https://www.instagram.com/p/{shortcode}/",
            temp_dir=temp_dir,
            content_type=content_type
        )
        if gql_res and gql_res.success:
            return gql_res

        embed_res = await self._download_post_via_embed(shortcode, temp_dir, content_type)
        if embed_res and embed_res.success:
            return embed_res

        if account_pool.has_connected_account():
            auth_res = await self._download_post_with_account(
                url=f"https://www.instagram.com/p/{shortcode}/",
                shortcode=shortcode,
                temp_dir=temp_dir,
                content_type=content_type
            )
            if auth_res and auth_res.success:
                return auth_res

        return DownloadResult(
            success=False, content_type=content_type, shortcode=shortcode,
            caption=None, error_message="عکس پست یافت نشد. ممکن است پیج خصوصی باشد.",
            temp_dir=temp_dir, non_retryable=True
        )

    def _extract_info(self, url: str, ydl_opts: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            return ydl.extract_info(url, download=True)

    async def _process_extracted_info(
        self,
        info: Dict[str, Any],
        temp_dir: Path,
        content_type: str,
        shortcode: Optional[str]
    ) -> DownloadResult:
        caption = info.get('description') or info.get('title') or ""
        items: List[DownloadedMedia] = []

        entries = info.get('entries')
        if entries:
            for entry in entries:
                if not entry:
                    continue
                media_item = await self._find_media_in_dir(temp_dir, entry)
                if media_item:
                    items.append(media_item)
        else:
            media_item = await self._find_media_in_dir(temp_dir, info)
            if media_item:
                items.append(media_item)

        VIDEO_EXTS = {'.mp4', '.mov', '.mkv', '.webm', '.m4v'}
        PHOTO_EXTS = {'.jpg', '.jpeg', '.png', '.webp'}
        video_stems_in_items = {it.file_path.stem for it in items if it.media_type == 'video'}

        all_files = sorted(temp_dir.glob('*'), key=lambda f: (0 if f.suffix.lower() in VIDEO_EXTS else 1, f.name))

        for f in all_files:
            if not f.is_file() or f.suffix.lower() == '.mp3':
                continue
            if any(it.file_path == f for it in items):
                continue

            ext = f.suffix.lower()
            if ext in VIDEO_EXTS:
                mp3_path = await extract_audio_from_video(f)
                items.append(DownloadedMedia(
                    media_type='video',
                    file_path=f,
                    file_name=f.name,
                    file_size=f.stat().st_size,
                    caption=caption[:1000] if caption else None,
                    audio_path=mp3_path
                ))
                video_stems_in_items.add(f.stem)
            elif ext in PHOTO_EXTS:
                if f.stem in video_stems_in_items:
                    continue
                if f.stat().st_size < 5120:
                    continue
                items.append(DownloadedMedia(
                    media_type='photo',
                    file_path=f,
                    file_name=f.name,
                    file_size=f.stat().st_size,
                    caption=caption[:1000] if caption else None
                ))

        if not items:
            return DownloadResult(
                success=False,
                content_type=content_type,
                shortcode=shortcode,
                caption=caption,
                error_message="فایلی برای دانلود یافت نشد یا ممکن است محتوا خصوصی باشد.",
                temp_dir=temp_dir
            )

        final_content_type = 'carousel' if len(items) > 1 else content_type
        return DownloadResult(
            success=True,
            content_type=final_content_type,
            shortcode=shortcode,
            caption=caption[:1000] if caption else None,
            items=items,
            temp_dir=temp_dir
        )

    async def _find_media_in_dir(self, temp_dir: Path, entry: Dict[str, Any]) -> Optional[DownloadedMedia]:
        entry_id = entry.get('id')
        VIDEO_EXTS = {'.mp4', '.mov', '.mkv', '.webm', '.m4v'}
        PHOTO_EXTS = {'.jpg', '.jpeg', '.png', '.webp'}

        candidates = [f for f in temp_dir.iterdir()
                      if f.is_file() and not f.name.endswith('.mp3')
                      and (not entry_id or entry_id in f.name)]

        for f in sorted(candidates):
            if f.suffix.lower() not in VIDEO_EXTS:
                continue
            mp3_path = await extract_audio_from_video(f)
            return DownloadedMedia(
                media_type='video',
                file_path=f,
                file_name=f.name,
                file_size=f.stat().st_size,
                caption=entry.get('description'),
                width=int(entry['width']) if entry.get('width') else None,
                height=int(entry['height']) if entry.get('height') else None,
                duration=int(round(float(entry['duration']))) if entry.get('duration') is not None else None,
                audio_path=mp3_path
            )

        for f in sorted(candidates):
            if f.suffix.lower() not in PHOTO_EXTS:
                continue
            return DownloadedMedia(
                media_type='photo',
                file_path=f,
                file_name=f.name,
                file_size=f.stat().st_size,
                caption=entry.get('description'),
                width=entry.get('width'),
                height=entry.get('height')
            )

        return None

    # ------------------------------------------------------------------
    # PROFILE AVATAR (COOKIELESS-FIRST VIA EMBED, OPTIONAL COOKIE FALLBACK)
    # ------------------------------------------------------------------
    def _fetch_profile_via_embed_sync(self, username: str) -> Optional[Dict[str, Any]]:
        """Fetches public profile metadata & avatar URL from /{username}/embed/ without any login/cookies."""
        clean_user = username.strip().lstrip('@')
        try:
            with curl_requests.Session(impersonate="chrome") as sess:
                resp = sess.get(
                    f"https://www.instagram.com/{clean_user}/embed/",
                    proxies=self._get_proxies_dict(),
                    timeout=18
                )
                if resp.status_code != 200:
                    return None
                ctx_root = _extract_context_json(resp.text or "")
                if not ctx_root:
                    return None
                ctx = ctx_root.get('context') or {}
                if not ctx.get('profile_pic_url') and not ctx.get('username'):
                    return None
                return {
                    'pk': str(ctx.get('owner_id') or ''),
                    'username': ctx.get('username') or clean_user,
                    'full_name': ctx.get('full_name') or '',
                    'profile_pic_url': ctx.get('profile_pic_url') or '',
                    'is_private': False,
                    'is_verified': bool(ctx.get('is_verified') or ctx.get('verified')),
                    'followers_count': ctx.get('followers_count'),
                    'posts_count': ctx.get('posts_count'),
                    'has_public_story': bool(ctx.get('has_public_story')),
                }
        except Exception as e:
            logger.debug(f"Cookieless profile embed failed for @{clean_user}: {e}")
        return None

    def _fetch_profile_auth_sync(
        self,
        username: str,
        cookies: Dict[str, str],
        proxy_url: Optional[str] = None
    ) -> Tuple[Optional[Dict[str, Any]], bool, bool]:
        """
        Authenticated profile fallback via curl_cffi (for private profiles when cookieless embed fails).
        Returns (user_info, auth_failed, rate_limited).
        """
        clean_user = username.strip().lstrip('@')
        proxies = self._get_proxies_dict(proxy_url)
        try:
            with curl_requests.Session(impersonate="chrome") as sess:
                for k, v in cookies.items():
                    sess.cookies.set(k, v, domain=".instagram.com")
                resp = sess.get(
                    f"https://www.instagram.com/{clean_user}/",
                    proxies=proxies,
                    timeout=18,
                    allow_redirects=True
                )
                final_url = str(resp.url or "")
                if "/accounts/login" in final_url or "/challenge" in final_url or "/checkpoint" in final_url:
                    return None, True, False
                if resp.status_code == 429:
                    return None, False, True
                if resp.status_code != 200:
                    return None, False, False

                text = resp.text or ""
                if "Sorry, this page isn't available" in text:
                    return None, False, False

                m_pic = (
                    re.search(r'"profile_pic_url_hd"\s*:\s*"([^"]+)"', text)
                    or re.search(r'"profile_pic_url"\s*:\s*"([^"]+)"', text)
                    or re.search(r'<meta[^>]+property="og:image"[^>]+content="([^"]+)"', text)
                )
                if not m_pic:
                    return None, False, False

                pic_url = m_pic.group(1).replace('\\u0026', '&').replace('&amp;', '&').replace('\\/', '/')
                m_name = re.search(r'"full_name"\s*:\s*"([^"]*)"', text)
                m_priv = re.search(r'"is_private"\s*:\s*(true|false)', text)
                m_ver = re.search(r'"is_verified"\s*:\s*(true|false)', text)
                m_uid = re.search(r'"profile_id"\s*:\s*"(\d+)"', text)

                full_name = ""
                if m_name:
                    try:
                        full_name = json.loads(f'"{m_name.group(1)}"')
                    except Exception:
                        full_name = m_name.group(1)

                return {
                    'pk': m_uid.group(1) if m_uid else '',
                    'username': clean_user,
                    'full_name': full_name,
                    'profile_pic_url': pic_url,
                    'is_private': (m_priv.group(1) == 'true') if m_priv else False,
                    'is_verified': (m_ver.group(1) == 'true') if m_ver else False,
                }, False, False
        except Exception as e:
            logger.warning(f"Authenticated profile HTML fetch failed for @{clean_user}: {e}")
        return None, False, False

    async def _download_profile_avatar(self, username: str, url: str) -> DownloadResult:
        """Fetches the profile picture for an Instagram account (cookieless-first)."""
        clean_user = username.strip().lstrip('@')
        job_id = uuid.uuid4().hex[:10]
        temp_dir = settings.DOWNLOADS_DIR / f"avatar_{job_id}"
        temp_dir.mkdir(parents=True, exist_ok=True)
        loop = asyncio.get_running_loop()

        # ── Tier 1: Cookieless Public Profile Embed (ZERO account/cookie) ──
        try:
            u_info = await loop.run_in_executor(None, lambda: self._fetch_profile_via_embed_sync(clean_user))
            if u_info and u_info.get('profile_pic_url'):
                resolved_username = u_info.get('username') or clean_user
                pic_bytes = await loop.run_in_executor(
                    None, lambda u=u_info['profile_pic_url']: self._download_bytes_sync(u)
                )
                if pic_bytes and len(pic_bytes) > 500:
                    out_file = temp_dir / f"{resolved_username}_profile.jpg"
                    out_file.write_bytes(pic_bytes)

                    cap_lines = [f"👤 عکس پروفایل: @{resolved_username}"]
                    if u_info.get('full_name'):
                        cap_lines.append(f"🏷 نام: {u_info['full_name']}")
                    followers_str = _format_compact_number(u_info.get('followers_count'))
                    posts_str = _format_compact_number(u_info.get('posts_count'))
                    stats_parts = []
                    if followers_str:
                        stats_parts.append(f"👥 فالوئر: {followers_str}")
                    if posts_str:
                        stats_parts.append(f"📷 پست‌ها: {posts_str}")
                    if stats_parts:
                        cap_lines.append(" | ".join(stats_parts))
                    cap_lines.append("🔓 نوع پیج: عمومی (Public)")
                    if u_info.get('is_verified'):
                        cap_lines.append("⭐ وضعیت: تایید شده (تیک آبی)")
                    if u_info.get('has_public_story'):
                        cap_lines.append("📸 این کاربر استوری فعال دارد.")
                    caption = "\n".join(cap_lines)

                    logger.info(f"Cookieless Profile Embed SUCCESS for @{resolved_username}")
                    return DownloadResult(
                        success=True,
                        content_type='profile',
                        shortcode=resolved_username,
                        caption=caption,
                        items=[
                            DownloadedMedia(
                                media_type='photo',
                                file_path=out_file,
                                file_name=out_file.name,
                                file_size=out_file.stat().st_size,
                                caption=caption
                            )
                        ],
                        temp_dir=temp_dir
                    )
        except Exception as e:
            logger.warning(f"Cookieless profile embed failed for @{clean_user}: {e}")

        # ── Tier 2: Optional Authenticated Fallback (e.g. private profiles) via curl_cffi ──
        if account_pool.has_connected_account():
            account = await account_pool.acquire_account()
            if account:
                cookies = account.get_cookies_dict()
                active_proxy = account.proxy or settings.INSTAGRAM_PROXY
                try:
                    u_info, auth_failed, rate_limited = await loop.run_in_executor(
                        None, lambda: self._fetch_profile_auth_sync(clean_user, cookies, active_proxy)
                    )
                    if rate_limited:
                        account_pool.mark_rate_limited(account)
                    elif auth_failed:
                        await account_pool.mark_failed(account, reason="login_required / challenge during profile fetch")
                    elif u_info and u_info.get('profile_pic_url'):
                        pic_bytes = await loop.run_in_executor(
                            None, lambda u=u_info['profile_pic_url']: self._download_bytes_sync(u)
                        )
                        if pic_bytes and len(pic_bytes) > 500:
                            out_file = temp_dir / f"{clean_user}_profile.jpg"
                            out_file.write_bytes(pic_bytes)

                            full_name = u_info.get('full_name', '')
                            is_priv = u_info.get('is_private', False)
                            is_ver = u_info.get('is_verified', False)

                            cap_lines = [f"👤 عکس پروفایل: @{clean_user}"]
                            if full_name:
                                cap_lines.append(f"🏷 نام: {full_name}")
                            cap_lines.append(f"{'🔒' if is_priv else '🔓'} نوع پیج: {'خصوصی (Private)' if is_priv else 'عمومی (Public)'}")
                            if is_ver:
                                cap_lines.append("⭐ وضعیت: تایید شده (تیک آبی)")
                            caption = "\n".join(cap_lines)

                            account_pool.mark_success(account)
                            return DownloadResult(
                                success=True,
                                content_type='profile',
                                shortcode=clean_user,
                                caption=caption,
                                items=[
                                    DownloadedMedia(
                                        media_type='photo',
                                        file_path=out_file,
                                        file_name=out_file.name,
                                        file_size=out_file.stat().st_size,
                                        caption=caption
                                    )
                                ],
                                temp_dir=temp_dir
                            )
                except Exception as e:
                    logger.warning(f"Authenticated profile avatar fallback failed for @{clean_user}: {e}")

        error_msg = (
            f"دریافت عکس پروفایل @{clean_user} انجام نشد.\n\n"
            "💡 ممکن است آیدی پیج اشتباه باشد یا پیج مورد نظر خصوصی (Private) باشد."
        )
        return DownloadResult(
            success=False,
            content_type='profile',
            shortcode=clean_user,
            caption=None,
            error_message=error_msg,
            temp_dir=temp_dir,
            non_retryable=True
        )

    # ------------------------------------------------------------------
    # STORIES & HIGHLIGHTS (2026 curl_cffi Relay data-sjs + fb_dtsg GraphQL)
    # ------------------------------------------------------------------
    def _fetch_stories_sjs_sync(
        self,
        username: str,
        cookies: Dict[str, str],
        proxy_url: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Fetches active stories directly from https://www.instagram.com/stories/{username}/
        SSR data-sjs payload using curl_cffi Chrome TLS impersonation.
        """
        clean_user = username.strip().lstrip('@')
        proxies = self._get_proxies_dict(proxy_url)
        out: Dict[str, Any] = {
            "username": clean_user,
            "items": [],
            "auth_failed": False,
            "rate_limited": False,
            "not_found": False,
            "is_private": False,
            "no_stories": False,
        }
        try:
            with curl_requests.Session(impersonate="chrome") as sess:
                for k, v in cookies.items():
                    sess.cookies.set(k, v, domain=".instagram.com")
                resp = sess.get(
                    f"https://www.instagram.com/stories/{clean_user}/",
                    proxies=proxies,
                    timeout=20,
                    allow_redirects=True
                )
                final_url = str(resp.url or "")
                html_text = resp.text or ""

                if resp.status_code == 429:
                    out["rate_limited"] = True
                    return out
                if "/accounts/login" in final_url or "/challenge" in final_url or "/checkpoint" in final_url or resp.status_code in (401, 403):
                    out["auth_failed"] = True
                    return out
                if resp.status_code == 404 or "Sorry, this page isn't available" in html_text:
                    out["not_found"] = True
                    return out

                # If redirected away from /stories/ back to profile page -> either private or no active stories
                if "/stories/" not in final_url.lower():
                    if '"is_private":true' in html_text or 'This account is private' in html_text:
                        out["is_private"] = True
                    else:
                        out["no_stories"] = True
                    return out

                reels = _extract_reels_from_sjs(html_text)
                if reels:
                    rm = reels[0]
                    u_obj = rm.get("user") or {}
                    if u_obj.get("username"):
                        out["username"] = u_obj["username"]
                    if u_obj.get("is_private"):
                        out["is_private"] = True
                    out["items"] = rm.get("items") or []
                    if not out["items"]:
                        out["no_stories"] = True
                else:
                    if '"is_private":true' in html_text:
                        out["is_private"] = True
                    else:
                        out["no_stories"] = True
        except Exception as e:
            logger.warning(f"Stories SSR fetch error for @{clean_user}: {e}")
        return out

    def _download_media_batch_sync(
        self,
        entries: List[Tuple[str, str, Path]],
        cookies: Optional[Dict[str, str]] = None,
        proxy_url: Optional[str] = None
    ) -> List[Tuple[str, Path, int]]:
        """Downloads multiple media files efficiently over a single keep-alive curl_cffi session."""
        proxies = self._get_proxies_dict(proxy_url)
        results: List[Tuple[str, Path, int]] = []
        with curl_requests.Session(impersonate="chrome") as sess:
            if cookies:
                for k, v in cookies.items():
                    sess.cookies.set(k, v, domain=".instagram.com")
            for m_type, m_url, out_path in entries:
                try:
                    resp = sess.get(
                        m_url,
                        headers={"Referer": "https://www.instagram.com/"},
                        proxies=proxies,
                        timeout=45
                    )
                    if resp.status_code == 200 and resp.content and len(resp.content) > 500:
                        out_path.write_bytes(resp.content)
                        results.append((m_type, out_path, len(resp.content)))
                except Exception as e:
                    logger.warning(f"Failed downloading item {out_path.name}: {e}")
        return results

    async def download_user_stories(
        self,
        username: str,
        target_story_ids: Optional[List[str]] = None
    ) -> DownloadResult:
        """Fetches active stories using a connected cookie account via curl_cffi Relay SSR."""
        clean_user = username.strip().lstrip('@')
        job_id = uuid.uuid4().hex[:10]
        temp_dir = settings.DOWNLOADS_DIR / f"story_{job_id}"
        temp_dir.mkdir(parents=True, exist_ok=True)

        is_avail, _ = account_pool.get_availability_status()
        if not is_avail:
            return DownloadResult(
                success=False,
                content_type='story',
                shortcode=clean_user,
                caption=None,
                error_message=NO_ACCOUNT_STORIES_MSG,
                temp_dir=temp_dir,
                non_retryable=True
            )

        account = await account_pool.acquire_account()
        if not account:
            return DownloadResult(
                success=False,
                content_type='story',
                shortcode=clean_user,
                caption=None,
                error_message=NO_ACCOUNT_STORIES_MSG,
                temp_dir=temp_dir,
                non_retryable=True
            )

        cookies = account.get_cookies_dict()
        active_proxy = account.proxy or settings.INSTAGRAM_PROXY
        loop = asyncio.get_running_loop()

        res_data = await loop.run_in_executor(
            None, lambda: self._fetch_stories_sjs_sync(clean_user, cookies, active_proxy)
        )

        if res_data["rate_limited"]:
            account_pool.mark_rate_limited(account)
            return DownloadResult(
                success=False,
                content_type='story',
                shortcode=clean_user,
                caption=None,
                error_message="اکانت متصل به دلیل محدودیت ساعتی اینستاگرام موقتاً در حال استراحت است. لطفاً دقایقی دیگر تلاش کنید.",
                temp_dir=temp_dir,
                non_retryable=True
            )

        if res_data["auth_failed"]:
            await account_pool.mark_failed(account, reason="login_required / challenge during stories fetch")
            return DownloadResult(
                success=False,
                content_type='story',
                shortcode=clean_user,
                caption=None,
                error_message=NO_ACCOUNT_STORIES_MSG,
                temp_dir=temp_dir,
                non_retryable=True
            )

        clean_user = res_data["username"] or clean_user
        story_items = res_data["items"]

        if story_items:
            if target_story_ids == ['__NEWEST__']:
                story_items = [story_items[-1]]
            elif target_story_ids:
                matching = [
                    s for s in story_items
                    if str(s.get('id') or s.get('pk') or '') in target_story_ids
                    or str(s.get('pk') or '') in target_story_ids
                    or str(s.get('id') or '').split('_')[0] in target_story_ids
                ]
                story_items = matching if matching else [story_items[-1]]

            download_plan: List[Tuple[str, str, Path]] = []
            for idx, s_item in enumerate(story_items, 1):
                is_video = (s_item.get('media_type') == 2) or bool(s_item.get('video_versions'))
                file_url = None
                if is_video:
                    bv = _pick_best_video(s_item.get('video_versions') or [])
                    file_url = bv['url'] if bv else None
                else:
                    bi = _pick_best_image((s_item.get('image_versions2') or {}).get('candidates') or [])
                    file_url = bi['url'] if bi else None

                if file_url:
                    ext = ".mp4" if is_video else ".jpg"
                    out_file = temp_dir / f"story_{clean_user}_{idx}{ext}"
                    download_plan.append(('video' if is_video else 'photo', file_url, out_file))

            downloaded = await loop.run_in_executor(
                None, lambda: self._download_media_batch_sync(download_plan, cookies=cookies, proxy_url=active_proxy)
            )

            items: List[DownloadedMedia] = []
            for idx, (m_type, out_file, fsize) in enumerate(downloaded, 1):
                mp3_path = None
                if m_type == 'video' and len(downloaded) == 1:
                    mp3_path = await extract_audio_from_video(out_file)
                items.append(DownloadedMedia(
                    media_type=m_type,
                    file_path=out_file,
                    file_name=out_file.name,
                    file_size=fsize,
                    caption=f"📸 استوری {idx} از @{clean_user}",
                    audio_path=mp3_path
                ))

            if items:
                account_pool.mark_success(account)
                caption_text = (
                    f"📸 استوری جدید @{clean_user}" if (target_story_ids and len(items) == 1)
                    else (f"📸 {len(items)} استوری جدید @{clean_user}" if target_story_ids
                    else f"📸 استوری‌های فعال @{clean_user} ({len(items)} استوری)")
                )
                return DownloadResult(
                    success=True,
                    content_type='story',
                    shortcode=clean_user,
                    caption=caption_text,
                    items=items,
                    temp_dir=temp_dir
                )

        if res_data["is_private"]:
            err = f"پیج @{clean_user} خصوصی (Private) است و امکان مشاهده استوری‌های آن وجود ندارد."
        elif res_data["not_found"]:
            err = f"پیج @{clean_user} در اینستاگرام یافت نشد.\n💡 لطفاً از صحیح بودن املای آیدی پیج اطمینان حاصل کنید."
        else:
            account_pool.mark_success(account)
            err = f"کاربر @{clean_user} در حال حاضر هیچ استوری فعالی ندارد."

        return DownloadResult(
            success=False,
            content_type='story',
            shortcode=clean_user,
            caption=None,
            error_message=err,
            temp_dir=temp_dir,
            non_retryable=True
        )

    def _fetch_highlights_tray_sync(
        self,
        username: str,
        cookies: Dict[str, str],
        proxy_url: Optional[str] = None
    ) -> Tuple[List[Dict[str, Any]], bool, bool]:
        """
        Fetches a user's highlights tray using curl_cffi + logged-in GraphQL
        (PolarisProfileStoryHighlightsTrayContentQuery with fb_dtsg & lsd).
        Returns (highlights_list, auth_failed, rate_limited).
        """
        clean_user = username.strip().lstrip('@')
        proxies = self._get_proxies_dict(proxy_url)
        highlights: List[Dict[str, Any]] = []

        try:
            with curl_requests.Session(impersonate="chrome") as sess:
                for k, v in cookies.items():
                    sess.cookies.set(k, v, domain=".instagram.com")

                prof_resp = sess.get(
                    f"https://www.instagram.com/{clean_user}/",
                    proxies=proxies,
                    timeout=18,
                    allow_redirects=True
                )
                final_url = str(prof_resp.url or "")
                html_text = prof_resp.text or ""

                if prof_resp.status_code == 429:
                    return [], False, True
                if "/accounts/login" in final_url or "/challenge" in final_url or "/checkpoint" in final_url or prof_resp.status_code in (401, 403):
                    return [], True, False
                if prof_resp.status_code != 200 or "Sorry, this page isn't available" in html_text:
                    return [], False, False

                uid_m = re.search(r'"profile_id"\s*:\s*"(\d+)"', html_text)
                if not uid_m:
                    # Fallback to embed owner_id
                    emb = self._fetch_profile_via_embed_sync(clean_user)
                    target_uid = emb.get('pk') if emb else None
                else:
                    target_uid = uid_m.group(1)

                if not target_uid:
                    return [], False, False

                lsd_m = re.search(r'\["LSD",\[\],\{"token":"([^"]+)"', html_text) or re.search(r'"l":"([^"]+)"', html_text)
                dtsg_m = re.search(r'\["DTSGInitialData",\[\],\{"token":"([^"]+)"', html_text) or re.search(r'"dtsg":\{"token":"([^"]+)"', html_text)
                lsd = lsd_m.group(1) if lsd_m else ""
                dtsg = dtsg_m.group(1) if dtsg_m else ""
                csrf = sess.cookies.get("csrftoken") or cookies.get("csrftoken", "")

                gql_resp = sess.post(
                    "https://www.instagram.com/graphql/query",
                    headers={
                        "X-IG-App-ID": _IG_WEB_APP_ID,
                        "X-ASBD-ID": _IG_ASBD_ID,
                        "X-FB-Friendly-Name": "PolarisProfileStoryHighlightsTrayContentQuery",
                        "X-CSRFToken": csrf,
                        "X-FB-LSD": lsd,
                        "Origin": "https://www.instagram.com",
                        "Referer": f"https://www.instagram.com/{clean_user}/",
                        "Accept": "*/*",
                    },
                    data={
                        "av": cookies.get("ds_user_id", "0"),
                        "__d": "www",
                        "__user": "0",
                        "__a": "1",
                        "fb_dtsg": dtsg,
                        "lsd": lsd,
                        "fb_api_caller_class": "RelayModern",
                        "fb_api_req_friendly_name": "PolarisProfileStoryHighlightsTrayContentQuery",
                        "variables": json.dumps({"user_id": str(target_uid)}, separators=(",", ":")),
                        "server_timestamps": "true",
                        "doc_id": _HIGHLIGHTS_TRAY_DOC_ID,
                    },
                    proxies=proxies,
                    timeout=18
                )
                if gql_resp.status_code == 429:
                    return [], False, True
                if gql_resp.status_code in (401, 403):
                    return [], True, False
                if gql_resp.status_code == 200 and (gql_resp.text or "").strip().startswith("{"):
                    data = gql_resp.json()
                    edges = ((data.get("data") or {}).get("highlights") or {}).get("edges") or []
                    for edge in edges:
                        node = edge.get("node") if isinstance(edge, dict) else None
                        if not isinstance(node, dict) or not node.get("id"):
                            continue
                        cover_url = ((node.get("cover_media") or {}).get("cropped_image_version") or {}).get("url")
                        highlights.append({
                            "id": str(node.get("id")),
                            "title": node.get("title") or "هایلایت",
                            "cover_url": cover_url,
                            "media_count": int(node.get("media_count") or 0),
                            "user": clean_user,
                        })
        except Exception as e:
            logger.warning(f"Failed to fetch highlights tray for @{clean_user}: {e}")

        return highlights, False, False

    async def get_user_highlights(self, username: str) -> List[Dict[str, Any]]:
        """Fetches the list of highlights for an Instagram user (requires connected cookie account)."""
        if not account_pool.has_connected_account():
            return []

        clean_user = username.strip().lstrip('@')
        account = await account_pool.acquire_account()
        if not account:
            return []

        cookies = account.get_cookies_dict()
        active_proxy = account.proxy or settings.INSTAGRAM_PROXY
        loop = asyncio.get_running_loop()

        highlights, auth_failed, rate_limited = await loop.run_in_executor(
            None, lambda: self._fetch_highlights_tray_sync(clean_user, cookies, active_proxy)
        )
        if rate_limited:
            account_pool.mark_rate_limited(account)
        elif auth_failed:
            await account_pool.mark_failed(account, reason="login_required / challenge during highlights tray")
        elif highlights:
            account_pool.mark_success(account)
        return highlights

    def _fetch_highlight_sjs_sync(
        self,
        highlight_id: str,
        cookies: Dict[str, str],
        proxy_url: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Fetches all stories in an Instagram highlight from /stories/highlights/{numeric_id}/
        SSR data-sjs payload using curl_cffi Chrome TLS impersonation.
        """
        numeric_id = highlight_id.split(":")[-1].strip()
        proxies = self._get_proxies_dict(proxy_url)
        out: Dict[str, Any] = {
            "title": "هایلایت",
            "owner_username": "",
            "items": [],
            "auth_failed": False,
            "rate_limited": False,
        }
        try:
            with curl_requests.Session(impersonate="chrome") as sess:
                for k, v in cookies.items():
                    sess.cookies.set(k, v, domain=".instagram.com")
                resp = sess.get(
                    f"https://www.instagram.com/stories/highlights/{numeric_id}/",
                    proxies=proxies,
                    timeout=22,
                    allow_redirects=True
                )
                final_url = str(resp.url or "")
                html_text = resp.text or ""

                if resp.status_code == 429:
                    out["rate_limited"] = True
                    return out
                if "/accounts/login" in final_url or "/challenge" in final_url or "/checkpoint" in final_url or resp.status_code in (401, 403):
                    out["auth_failed"] = True
                    return out
                if resp.status_code != 200:
                    return out

                reels = _extract_reels_from_sjs(html_text)
                target_reel = None
                expected_id = f"highlight:{numeric_id}"
                for r in reels:
                    if str(r.get("id") or "") == expected_id:
                        target_reel = r
                        break
                if not target_reel and reels:
                    target_reel = reels[0]

                if target_reel:
                    out["title"] = target_reel.get("title") or "هایلایت"
                    out["owner_username"] = (target_reel.get("user") or {}).get("username") or ""
                    out["items"] = target_reel.get("items") or []
        except Exception as e:
            logger.warning(f"Highlight SSR fetch error for {highlight_id}: {e}")
        return out

    async def download_highlight(self, highlight_id: str) -> DownloadResult:
        """Downloads all stories inside an Instagram highlight (requires connected cookie account)."""
        h_id = highlight_id if highlight_id.startswith('highlight:') else f"highlight:{highlight_id}"

        job_id = uuid.uuid4().hex[:10]
        temp_dir = settings.DOWNLOADS_DIR / f"hl_{job_id}"
        temp_dir.mkdir(parents=True, exist_ok=True)

        is_avail, _ = account_pool.get_availability_status()
        if not is_avail:
            return DownloadResult(
                success=False,
                content_type='highlight',
                shortcode=h_id,
                caption=None,
                error_message=NO_ACCOUNT_STORIES_MSG,
                temp_dir=temp_dir,
                non_retryable=True
            )

        account = await account_pool.acquire_account()
        if not account:
            return DownloadResult(
                success=False,
                content_type='highlight',
                shortcode=h_id,
                caption=None,
                error_message=NO_ACCOUNT_STORIES_MSG,
                temp_dir=temp_dir,
                non_retryable=True
            )

        cookies = account.get_cookies_dict()
        active_proxy = account.proxy or settings.INSTAGRAM_PROXY
        loop = asyncio.get_running_loop()

        res_data = await loop.run_in_executor(
            None, lambda: self._fetch_highlight_sjs_sync(h_id, cookies, active_proxy)
        )

        if res_data["rate_limited"]:
            account_pool.mark_rate_limited(account)
            return DownloadResult(
                success=False,
                content_type='highlight',
                shortcode=h_id,
                caption=None,
                error_message="اکانت متصل به دلیل محدودیت ساعتی اینستاگرام موقتاً در حال استراحت است. لطفاً دقایقی دیگر تلاش کنید.",
                temp_dir=temp_dir,
                non_retryable=True
            )

        if res_data["auth_failed"]:
            await account_pool.mark_failed(account, reason="login_required / challenge during highlight fetch")
            return DownloadResult(
                success=False,
                content_type='highlight',
                shortcode=h_id,
                caption=None,
                error_message=NO_ACCOUNT_STORIES_MSG,
                temp_dir=temp_dir,
                non_retryable=True
            )

        highlight_title = res_data["title"]
        owner_username = res_data["owner_username"]
        story_items = res_data["items"]

        if story_items:
            download_plan: List[Tuple[str, str, Path]] = []
            for idx, s_item in enumerate(story_items, 1):
                is_video = (s_item.get('media_type') == 2) or bool(s_item.get('video_versions'))
                file_url = None
                if is_video:
                    bv = _pick_best_video(s_item.get('video_versions') or [])
                    file_url = bv['url'] if bv else None
                else:
                    bi = _pick_best_image((s_item.get('image_versions2') or {}).get('candidates') or [])
                    file_url = bi['url'] if bi else None

                if file_url:
                    ext = ".mp4" if is_video else ".jpg"
                    out_file = temp_dir / f"hl_{idx}{ext}"
                    download_plan.append(('video' if is_video else 'photo', file_url, out_file))

            downloaded = await loop.run_in_executor(
                None, lambda: self._download_media_batch_sync(download_plan, cookies=cookies, proxy_url=active_proxy)
            )

            items: List[DownloadedMedia] = []
            for idx, (m_type, out_file, fsize) in enumerate(downloaded, 1):
                mp3_path = None
                if m_type == 'video' and len(downloaded) == 1:
                    mp3_path = await extract_audio_from_video(out_file)
                items.append(DownloadedMedia(
                    media_type=m_type,
                    file_path=out_file,
                    file_name=out_file.name,
                    file_size=fsize,
                    caption=(
                        f"🌟 هایلایت «{highlight_title}»\nاستوری {idx} از @{owner_username}"
                        if owner_username else f"🌟 هایلایت «{highlight_title}» (استوری {idx})"
                    ),
                    audio_path=mp3_path
                ))

            if items:
                account_pool.mark_success(account)
                user_tag = f" @{owner_username}" if owner_username else ""
                caption_text = f"🌟 هایلایت «{highlight_title}»{user_tag} ({len(items)} استوری)"
                return DownloadResult(
                    success=True,
                    content_type='highlight',
                    shortcode=h_id,
                    caption=caption_text,
                    items=items,
                    temp_dir=temp_dir
                )

        return DownloadResult(
            success=False,
            content_type='highlight',
            shortcode=h_id,
            caption=None,
            error_message="دریافت هایلایت ناموفق بود. ممکن است هایلایت حذف شده یا پیج خصوصی باشد.",
            temp_dir=temp_dir,
            non_retryable=True
        )

    async def get_user_active_story_ids(self, username: str) -> List[str]:
        """Fetches list of active story IDs for a user without downloading media files (requires connected cookie account)."""
        if not account_pool.has_connected_account():
            return []

        clean_user = username.strip().lstrip('@')
        account = await account_pool.acquire_account()
        if not account:
            return []

        cookies = account.get_cookies_dict()
        active_proxy = account.proxy or settings.INSTAGRAM_PROXY
        loop = asyncio.get_running_loop()

        res_data = await loop.run_in_executor(
            None, lambda: self._fetch_stories_sjs_sync(clean_user, cookies, active_proxy)
        )
        if res_data["rate_limited"]:
            account_pool.mark_rate_limited(account)
            return []
        if res_data["auth_failed"]:
            await account_pool.mark_failed(account, reason="login_required / challenge during story monitor check")
            return []

        story_ids: List[str] = []
        for it in res_data["items"]:
            s_id = str(it.get("id") or it.get("pk") or "")
            if s_id:
                story_ids.append(s_id)

        if not res_data["not_found"]:
            account_pool.mark_success(account)
        return story_ids


downloader = InstagramDownloader()
