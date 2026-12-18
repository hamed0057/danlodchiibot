import asyncio
import hashlib
import html
import json
import logging
import re
import subprocess
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, unquote, urlparse

import imageio_ffmpeg
import yt_dlp
from curl_cffi import requests as curl_requests
from mutagen.id3 import APIC, TIT2, TPE1
from mutagen.mp3 import MP3

from bot.config import settings
from bot.downloader.spotify import spotify_downloader

logger = logging.getLogger(__name__)


class _SilentYdlLogger:
    def debug(self, msg):
        pass

    def warning(self, msg):
        pass

    def error(self, msg):
        pass


# ─────────────────────────────────────────────────────────────────
# URL Extraction & Parsing Patterns (TikTok, Pinterest, SoundCloud, Reddit)
# ─────────────────────────────────────────────────────────────────

TIKTOK_URL_PATTERN = re.compile(
    r'(https?://(?:(?:www|m|vm|vt)\.)?tiktok\.com/[^\s]+)',
    re.IGNORECASE
)
TIKTOK_ID_PATTERN = re.compile(
    r'tiktok\.com/(?:@[^/?#]+/(?:video|photo)/|v/|embed/v2/)(\d+)',
    re.IGNORECASE
)
TIKTOK_SHORT_PATTERN = re.compile(
    r'(?:(?:vm|vt)\.tiktok\.com|tiktok\.com/t)/([a-zA-Z0-9_-]+)',
    re.IGNORECASE
)

PINTEREST_URL_PATTERN = re.compile(
    r'(https?://(?:(?:[a-z]{2,3}\.)?pinterest\.[a-z.]+/pin/\d+[^\s]*|pin\.it/[a-zA-Z0-9_-]+[^\s]*))',
    re.IGNORECASE
)
PINTEREST_PIN_PATTERN = re.compile(
    r'pinterest\.[a-z.]+/pin/(\d+)',
    re.IGNORECASE
)
PINTEREST_SHORT_PATTERN = re.compile(
    r'pin\.it/([a-zA-Z0-9_-]+)',
    re.IGNORECASE
)

SOUNDCLOUD_URL_PATTERN = re.compile(
    r'(https?://(?:(?:www|m)\.)?soundcloud\.com/[^\s]+|https?://on\.soundcloud\.com/[a-zA-Z0-9_-]+[^\s]*)',
    re.IGNORECASE
)
SOUNDCLOUD_SHORT_PATTERN = re.compile(
    r'on\.soundcloud\.com/([a-zA-Z0-9_-]+)',
    re.IGNORECASE
)
SOUNDCLOUD_RESERVED = {
    'discover', 'search', 'stream', 'charts', 'upload', 'you', 'settings',
    'pages', 'terms-of-use', 'imprint', 'mobile', 'jobs', 'people', 'tags'
}

REDDIT_URL_PATTERN = re.compile(
    r'(https?://(?:(?:www|old|new|m|np)\.)?reddit\.com/(?:r/[^/\s]+/(?:comments|s)/[^\s]+|gallery/[a-zA-Z0-9]+[^\s]*)|https?://(?:redd\.it|v\.redd\.it)/[a-zA-Z0-9]+[^\s]*)',
    re.IGNORECASE
)
REDDIT_COMMENTS_PATTERN = re.compile(
    r'reddit\.com/r/([^/?#]+)/comments/([a-zA-Z0-9]+)',
    re.IGNORECASE
)
REDDIT_SHARE_PATTERN = re.compile(
    r'reddit\.com/r/([^/?#]+)/s/([a-zA-Z0-9]+)',
    re.IGNORECASE
)
REDDIT_GALLERY_PATTERN = re.compile(
    r'reddit\.com/gallery/([a-zA-Z0-9]+)',
    re.IGNORECASE
)
REDDIT_SHORT_PATTERN = re.compile(
    r'(?:redd\.it|v\.redd\.it)/([a-zA-Z0-9]+)',
    re.IGNORECASE
)


def _clean_extracted_url(url: str) -> str:
    return re.sub(r'[\)\]\>,\.;"\']+$', '', url.strip())


def extract_tiktok_url(text: str) -> Optional[str]:
    m = TIKTOK_URL_PATTERN.search(text or '')
    return _clean_extracted_url(m.group(0)) if m else None


def parse_tiktok_url(url: str) -> Tuple[str, Optional[str]]:
    if not url:
        return 'unknown', None
    m_id = TIKTOK_ID_PATTERN.search(url)
    if m_id:
        return 'tiktok', m_id.group(1)
    m_sh = TIKTOK_SHORT_PATTERN.search(url)
    if m_sh:
        return 'tiktok', m_sh.group(1)
    if 'tiktok.com' in url.lower():
        h = hashlib.md5(url.split('?')[0].encode()).hexdigest()[:12]
        return 'tiktok', h
    return 'unknown', None


def extract_pinterest_url(text: str) -> Optional[str]:
    m = PINTEREST_URL_PATTERN.search(text or '')
    return _clean_extracted_url(m.group(0)) if m else None


def parse_pinterest_url(url: str) -> Tuple[str, Optional[str]]:
    if not url:
        return 'unknown', None
    m_pin = PINTEREST_PIN_PATTERN.search(url)
    if m_pin:
        return 'pinterest', m_pin.group(1)
    m_sh = PINTEREST_SHORT_PATTERN.search(url)
    if m_sh:
        return 'pinterest', m_sh.group(1)
    return 'unknown', None


def extract_soundcloud_url(text: str) -> Optional[str]:
    m = SOUNDCLOUD_URL_PATTERN.search(text or '')
    return _clean_extracted_url(m.group(0)) if m else None


def parse_soundcloud_url(url: str) -> Tuple[str, Optional[str]]:
    if not url:
        return 'unknown', None
    m_sh = SOUNDCLOUD_SHORT_PATTERN.search(url)
    if m_sh:
        return 'soundcloud', f"s_{m_sh.group(1)}"
    parsed = urlparse(url)
    if 'soundcloud.com' not in (parsed.netloc or '').lower():
        return 'unknown', None
    parts = [p for p in parsed.path.strip('/').split('/') if p]
    if len(parts) < 2 or parts[0].lower() in SOUNDCLOUD_RESERVED:
        return 'unknown', None
    if len(parts) >= 3 and parts[1].lower() == 'sets':
        return 'soundcloud_collection', hashlib.md5(f"{parts[0]}/{parts[2]}".encode()).hexdigest()[:12]
    slug_hash = hashlib.md5(f"{parts[0].lower()}/{parts[1].lower()}".encode()).hexdigest()[:14]
    return 'soundcloud', slug_hash


def extract_reddit_url(text: str) -> Optional[str]:
    m = REDDIT_URL_PATTERN.search(text or '')
    return _clean_extracted_url(m.group(0)) if m else None


def parse_reddit_url(url: str) -> Tuple[str, Optional[str]]:
    if not url:
        return 'unknown', None
    m_c = REDDIT_COMMENTS_PATTERN.search(url)
    if m_c:
        return 'reddit', m_c.group(2)
    m_s = REDDIT_SHARE_PATTERN.search(url)
    if m_s:
        return 'reddit', f"s_{m_s.group(2)}"
    m_g = REDDIT_GALLERY_PATTERN.search(url)
    if m_g:
        return 'reddit', m_g.group(1)
    m_sh = REDDIT_SHORT_PATTERN.search(url)
    if m_sh:
        return 'reddit', m_sh.group(1)
    return 'unknown', None


# ─────────────────────────────────────────────────────────────────
# Shared Low-Level Helpers
# ─────────────────────────────────────────────────────────────────

def _resolve_redirect_sync(url: str, timeout: int = 12) -> str:
    try:
        with curl_requests.Session(impersonate="chrome") as sess:
            resp = sess.get(url, allow_redirects=True, timeout=timeout)
            if resp.url:
                return str(resp.url)
    except Exception as e:
        logger.debug(f"Redirect resolve failed for {url}: {e}")
    return url


def _download_http_file_sync(
    url: str,
    dest: Path,
    headers: Optional[Dict[str, str]] = None,
    timeout: int = 45,
    max_bytes: int = 100 * 1024 * 1024
) -> bool:
    try:
        with curl_requests.Session(impersonate="chrome") as sess:
            resp = sess.get(url, headers=headers or {}, timeout=timeout, allow_redirects=True)
            if resp.status_code != 200 or not resp.content:
                return False
            ct = (resp.headers.get("content-type") or "").lower()
            if "text/html" in ct and len(resp.content) < 250_000:
                return False
            if len(resp.content) < 2000 or len(resp.content) > max_bytes:
                return False
            dest.write_bytes(resp.content)
            return True
    except Exception as e:
        logger.debug(f"HTTP download error ({url[:70]}): {e}")
        return False


def _ext_from_url_or_bytes(url: str, data_prefix: bytes, default_ext: str = "jpg") -> str:
    if data_prefix[:4] == b'\x89PNG':
        return "png"
    if data_prefix[:4] == b'GIF8':
        return "gif"
    if data_prefix[:4] == b'RIFF' and data_prefix[8:12] == b'WEBP':
        return "webp"
    if data_prefix[4:8] == b'ftyp':
        return "mp4"
    low = url.split('?')[0].lower()
    for ext in ("mp4", "jpg", "jpeg", "png", "webp", "gif"):
        if low.endswith(f".{ext}"):
            return "jpg" if ext == "jpeg" else ext
    return default_ext


# ─────────────────────────────────────────────────────────────────
# 1. TikTok Downloader (100% Cookieless — No Watermark HD + Photo Slides)
# ─────────────────────────────────────────────────────────────────

class TikTokDownloader:
    def _download_tikwm_sync(self, url: str, temp_dir: Path) -> Optional[Dict[str, Any]]:
        try:
            with curl_requests.Session(impersonate="chrome") as sess:
                resp = sess.post(
                    "https://www.tikwm.com/api/",
                    data={"url": url, "hd": 1},
                    timeout=18
                )
                if resp.status_code != 200:
                    return None
                payload = resp.json()
                if payload.get("code") != 0 or not isinstance(payload.get("data"), dict):
                    return None
                data = payload["data"]
                video_id = str(data.get("id") or "")
                author = (data.get("author") or {}).get("unique_id") or ""
                title = (data.get("title") or "").strip()
                caption = f"{title}\n\n👤 @{author}" if (title and author) else (title or (f"👤 @{author}" if author else ""))
                duration = data.get("duration") or None

                # Case A: TikTok Photo Slideshow (Carousel)
                images = data.get("images") or []
                if images and isinstance(images, list):
                    saved_items = []
                    for idx, img_url in enumerate(images[:20], 1):
                        dest = temp_dir / f"tt_slide_{idx}.jpg"
                        if _download_http_file_sync(img_url, dest, timeout=25):
                            saved_items.append({
                                "media_type": "photo",
                                "file_path": dest,
                                "file_name": f"tiktok_{video_id or idx}_{idx}.jpg",
                            })
                    if saved_items:
                        return {
                            "shortcode": video_id,
                            "caption": caption,
                            "items": saved_items,
                        }

                # Case B: No-Watermark Video (prefer HD if <= 49MB, else standard no-watermark play)
                limit_bytes = (2000 if settings.LOCAL_BOT_API_URL else 49) * 1024 * 1024
                hd_url = data.get("hdplay")
                sd_url = data.get("play") or data.get("wmplay")
                candidate_urls = [u for u in (hd_url, sd_url) if u]
                for idx, v_url in enumerate(candidate_urls):
                    dest = temp_dir / f"tiktok_{video_id or 'vid'}.mp4"
                    if _download_http_file_sync(v_url, dest, timeout=60, max_bytes=limit_bytes):
                        return {
                            "shortcode": video_id,
                            "caption": caption,
                            "items": [{
                                "media_type": "video",
                                "file_path": dest,
                                "file_name": f"tiktok_{video_id or 'video'}.mp4",
                                "duration": duration,
                            }]
                        }
        except Exception as e:
            logger.debug(f"TikTok Tier 1 failed: {e}")
        return None

    def _download_ytdlp_sync(self, url: str, temp_dir: Path) -> Optional[Dict[str, Any]]:
        out_tmpl = str(temp_dir / "tt_%(id)s.%(ext)s")
        opts = {
            'format': 'best[ext=mp4][filesize<49M]/best[ext=mp4]/best',
            'outtmpl': out_tmpl,
            'ffmpeg_location': imageio_ffmpeg.get_ffmpeg_exe(),
            'quiet': True,
            'no_warnings': True,
            'noprogress': True,
            'logger': _SilentYdlLogger(),
            'retries': 2,
            'socket_timeout': 25,
        }
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
                if not info:
                    return None
                vid_id = str(info.get("id") or "")
                title = (info.get("description") or info.get("title") or "").strip()
                uploader = (info.get("uploader") or info.get("creator") or "").strip()
                caption = f"{title}\n\n👤 @{uploader}" if (title and uploader) else title
                for f in temp_dir.iterdir():
                    if f.is_file() and f.suffix.lower() in (".mp4", ".mov", ".webm") and f.stat().st_size > 10000:
                        return {
                            "shortcode": vid_id,
                            "caption": caption,
                            "items": [{
                                "media_type": "video",
                                "file_path": f,
                                "file_name": f"tiktok_{vid_id or 'video'}{f.suffix.lower()}",
                                "duration": info.get("duration"),
                                "width": info.get("width"),
                                "height": info.get("height"),
                            }]
                        }
        except Exception as e:
            logger.debug(f"TikTok Tier 2 (yt-dlp) failed: {e}")
        return None

    async def download(self, url: str):
        from bot.downloader.instagram import DownloadResult, DownloadedMedia

        _, shortcode = parse_tiktok_url(url)
        job_id = uuid.uuid4().hex[:10]
        temp_dir = settings.DOWNLOADS_DIR / f"tt_{job_id}"
        temp_dir.mkdir(parents=True, exist_ok=True)
        loop = asyncio.get_running_loop()

        # Resolve short share URLs first (vm.tiktok.com / vt.tiktok.com / tiktok.com/t/)
        if TIKTOK_SHORT_PATTERN.search(url):
            resolved = await loop.run_in_executor(None, lambda: _resolve_redirect_sync(url))
            if resolved and 'tiktok.com' in resolved.lower():
                url = resolved
                _, new_sc = parse_tiktok_url(url)
                if new_sc:
                    shortcode = new_sc

        data = await loop.run_in_executor(None, lambda: self._download_tikwm_sync(url, temp_dir))
        if not data:
            data = await loop.run_in_executor(None, lambda: self._download_ytdlp_sync(url, temp_dir))

        if not data or not data.get("items"):
            return DownloadResult(
                success=False,
                content_type='tiktok',
                shortcode=shortcode,
                caption=None,
                error_message="متأسفانه دانلود این ویدیو از تیک‌تاک ناموفق بود. ممکن است ویدیو حذف شده یا خصوصی باشد.",
                temp_dir=temp_dir,
                non_retryable=True
            )

        items: List[DownloadedMedia] = []
        for it in data["items"]:
            p: Path = it["file_path"]
            items.append(DownloadedMedia(
                media_type=it["media_type"],
                file_path=p,
                file_name=it["file_name"],
                file_size=p.stat().st_size,
                caption=data.get("caption") or None,
                duration=it.get("duration"),
                width=it.get("width"),
                height=it.get("height"),
            ))

        return DownloadResult(
            success=True,
            content_type='tiktok',
            shortcode=data.get("shortcode") or shortcode,
            caption=data.get("caption") or None,
            items=items,
            temp_dir=temp_dir
        )


# ─────────────────────────────────────────────────────────────────
# 2. Pinterest Downloader (100% Cookieless — Original HD Photo, Video, GIF)
# ─────────────────────────────────────────────────────────────────

class PinterestDownloader:
    def _download_ytdlp_video_sync(self, url: str, temp_dir: Path) -> Optional[Dict[str, Any]]:
        out_tmpl = str(temp_dir / "pin_%(id)s.%(ext)s")
        opts = {
            'format': 'best[ext=mp4]/bestvideo[ext=mp4]+bestaudio[ext=m4a]/best',
            'merge_output_format': 'mp4',
            'outtmpl': out_tmpl,
            'ffmpeg_location': imageio_ffmpeg.get_ffmpeg_exe(),
            'quiet': True,
            'no_warnings': True,
            'noprogress': True,
            'logger': _SilentYdlLogger(),
            'socket_timeout': 20,
        }
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
                if not info:
                    return None
                for f in temp_dir.iterdir():
                    if f.is_file() and f.suffix.lower() in (".mp4", ".mov", ".webm") and f.stat().st_size > 10000:
                        return {
                            "caption": (info.get("title") or info.get("description") or "").strip(),
                            "media_type": "video",
                            "file_path": f,
                            "file_name": f"pinterest_{info.get('id') or 'video'}.mp4",
                            "duration": info.get("duration"),
                            "width": info.get("width"),
                            "height": info.get("height"),
                        }
        except Exception as e:
            logger.debug(f"Pinterest yt-dlp (non-video or fallback): {e}")
        return None

    def _download_pin_page_sync(self, url: str, pin_id: str, temp_dir: Path) -> Optional[Dict[str, Any]]:
        try:
            with curl_requests.Session(impersonate="chrome") as sess:
                page_url = f"https://www.pinterest.com/pin/{pin_id}/" if pin_id.isdigit() else url
                resp = sess.get(page_url, timeout=16, allow_redirects=True)
                html_text = resp.text if resp.status_code == 200 else ""

                # Title via oEmbed (clean & reliable) or HTML <title>
                title = ""
                try:
                    oe = sess.get(f"https://www.pinterest.com/oembed.json?url={quote(page_url, safe='')}", timeout=8)
                    if oe.status_code == 200:
                        od = oe.json()
                        title = (od.get("title") or "").strip()
                        oembed_thumb = od.get("thumbnail_url")
                    else:
                        oembed_thumb = None
                except Exception:
                    oembed_thumb = None

                if not title and html_text:
                    mt = re.search(r'<title>([^<]+)</title>', html_text)
                    if mt:
                        title = html.unescape(mt.group(1)).replace(" | Pinterest", "").strip()

                # 1. Check for direct MP4 video in pin SSR HTML (e.g. Idea Pins / video pins)
                mp4_urls = re.findall(r'https://v1\.pinimg\.com/videos/[^"\'\\\s]+\.mp4', html_text)
                if mp4_urls:
                    # Prefer 720p/1080p mp4
                    mp4_urls.sort(key=lambda u: ("720p" in u or "1080p" in u), reverse=True)
                    dest = temp_dir / f"pinterest_{pin_id}.mp4"
                    if _download_http_file_sync(mp4_urls[0], dest, timeout=40):
                        return {
                            "caption": title,
                            "media_type": "video",
                            "file_path": dest,
                            "file_name": f"pinterest_{pin_id}.mp4",
                        }

                # 2. Check for original HD images / GIFs on i.pinimg.com
                orig_urls = re.findall(r'https://i\.pinimg\.com/originals/[a-zA-Z0-9/_.-]+\.(?:jpg|jpeg|png|webp|gif)', html_text)
                # Deduplicate preserving order
                seen = set()
                candidates = []
                for u in orig_urls:
                    if u not in seen:
                        seen.add(u)
                        candidates.append(u)

                # Upgrade oEmbed thumbnail to /originals/ and also keep 736x fallback
                if oembed_thumb:
                    upgraded = re.sub(r'i\.pinimg\.com/\d+x/', 'i.pinimg.com/originals/', oembed_thumb)
                    if upgraded not in seen:
                        candidates.append(upgraded)
                    if oembed_thumb not in seen:
                        candidates.append(oembed_thumb)

                # Fallback: 736x from HTML
                for u in re.findall(r'https://i\.pinimg\.com/736x/[a-zA-Z0-9/_.-]+\.(?:jpg|jpeg|png|webp)', html_text):
                    if u not in seen:
                        seen.add(u)
                        candidates.append(u)

                for img_url in candidates[:6]:
                    raw_dest = temp_dir / f"pinterest_{pin_id}_tmp"
                    if _download_http_file_sync(img_url, raw_dest, timeout=25):
                        ext = _ext_from_url_or_bytes(img_url, raw_dest.read_bytes()[:16], "jpg")
                        final_dest = temp_dir / f"pinterest_{pin_id}.{ext}"
                        raw_dest.replace(final_dest)
                        return {
                            "caption": title,
                            "media_type": "photo",
                            "file_path": final_dest,
                            "file_name": f"pinterest_{pin_id}.{ext}",
                        }
        except Exception as e:
            logger.debug(f"Pinterest page parse error: {e}")
        return None

    async def download(self, url: str):
        from bot.downloader.instagram import DownloadResult, DownloadedMedia

        _, shortcode = parse_pinterest_url(url)
        job_id = uuid.uuid4().hex[:10]
        temp_dir = settings.DOWNLOADS_DIR / f"pin_{job_id}"
        temp_dir.mkdir(parents=True, exist_ok=True)
        loop = asyncio.get_running_loop()

        # Resolve pin.it short URLs first
        if PINTEREST_SHORT_PATTERN.search(url):
            resolved = await loop.run_in_executor(None, lambda: _resolve_redirect_sync(url))
            if resolved and 'pinterest.' in resolved.lower():
                url = resolved
                _, new_sc = parse_pinterest_url(url)
                if new_sc:
                    shortcode = new_sc

        pin_id = shortcode or job_id
        # Try yt-dlp first for video pins; if not a video pin, parse pin HTML/oEmbed for original HD image/video
        data = await loop.run_in_executor(None, lambda: self._download_ytdlp_video_sync(url, temp_dir))
        if not data:
            data = await loop.run_in_executor(None, lambda: self._download_pin_page_sync(url, pin_id, temp_dir))

        if not data or not data.get("file_path"):
            return DownloadResult(
                success=False,
                content_type='pinterest',
                shortcode=shortcode,
                caption=None,
                error_message="محتوای این لینک پینترست یافت نشد. لطفاً از معتبر و عمومی بودن لینک پین اطمینان حاصل کنید.",
                temp_dir=temp_dir,
                non_retryable=True
            )

        fp: Path = data["file_path"]
        return DownloadResult(
            success=True,
            content_type='pinterest',
            shortcode=shortcode,
            caption=data.get("caption") or None,
            items=[DownloadedMedia(
                media_type=data["media_type"],
                file_path=fp,
                file_name=data["file_name"],
                file_size=fp.stat().st_size,
                caption=data.get("caption") or None,
                duration=data.get("duration"),
                width=data.get("width"),
                height=data.get("height"),
            )],
            temp_dir=temp_dir
        )


# ─────────────────────────────────────────────────────────────────
# 3. SoundCloud Downloader (100% Cookieless + Smart Go+ DRM Fallback)
# ─────────────────────────────────────────────────────────────────

class SoundCloudDownloader:
    def _download_direct_sync(self, url: str, temp_dir: Path) -> Tuple[Optional[Dict[str, Any]], bool]:
        """Returns (result_dict, was_drm_locked)."""
        out_tmpl = str(temp_dir / "sc_audio.%(ext)s")
        err_msgs: List[str] = []

        class _CaptureLogger(_SilentYdlLogger):
            def error(self, msg):
                err_msgs.append(str(msg))

        opts = {
            'format': 'bestaudio/best',
            'outtmpl': out_tmpl,
            'ffmpeg_location': imageio_ffmpeg.get_ffmpeg_exe(),
            'quiet': True,
            'no_warnings': True,
            'noprogress': True,
            'logger': _CaptureLogger(),
            'retries': 2,
            'socket_timeout': 25,
            'postprocessors': [{
                'key': 'FFmpegExtractAudio',
                'preferredcodec': 'mp3',
                'preferredquality': '192',
            }],
        }
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
                if info:
                    mp3_path = temp_dir / "sc_audio.mp3"
                    if not mp3_path.exists():
                        for cand in temp_dir.glob("*.mp3"):
                            mp3_path = cand
                            break
                    if mp3_path.exists() and mp3_path.stat().st_size > 20000:
                        title = (info.get("title") or "SoundCloud Track").strip()
                        artist = (info.get("uploader") or info.get("artist") or "SoundCloud").strip()
                        thumb_url = info.get("thumbnail")
                        dur = info.get("duration")
                        # Check if SoundCloud only gave a 30s Go+ preview (full duration much longer or DRM)
                        if dur and dur <= 32 and any("preview" in str(f.get("format_id", "")).lower() for f in (info.get("formats") or [])):
                            return None, True
                        return {
                            "mp3_path": mp3_path,
                            "title": title,
                            "artist": artist,
                            "duration": int(round(dur)) if dur else None,
                            "cover_url": thumb_url,
                        }, False
        except Exception as e:
            err_msgs.append(str(e))

        joined_err = " ".join(err_msgs).lower()
        is_drm = ("drm" in joined_err) or ("go+" in joined_err) or ("preview" in joined_err)
        return None, is_drm

    def _fetch_oembed_meta_sync(self, url: str) -> Optional[Dict[str, Any]]:
        try:
            with curl_requests.Session(impersonate="chrome") as sess:
                resp = sess.get(
                    "https://soundcloud.com/oembed",
                    params={"format": "json", "url": url},
                    timeout=10
                )
                if resp.status_code == 200:
                    d = resp.json()
                    raw_title = (d.get("title") or "").strip()
                    author = (d.get("author_name") or "").strip()
                    # SoundCloud oEmbed formats title as "<Track> by <Author>"
                    clean_title = re.sub(r'\s+by\s+' + re.escape(author) + r'$', '', raw_title, flags=re.IGNORECASE).strip() if author else raw_title
                    if clean_title:
                        thumb = d.get("thumbnail_url")
                        return {
                            "title": clean_title,
                            "artist": author or "SoundCloud",
                            "primary_artist": author.split(",")[0].strip() if author else "",
                            "duration": 0,
                            "cover_url": thumb.replace("-t500x500", "-t500x500") if thumb else None,
                            "thumb_url": thumb,
                        }
        except Exception as e:
            logger.debug(f"SoundCloud oEmbed failed: {e}")
        return None

    async def download(self, url: str):
        from bot.downloader.instagram import DownloadResult, DownloadedMedia

        content_type, shortcode = parse_soundcloud_url(url)
        job_id = uuid.uuid4().hex[:10]
        temp_dir = settings.DOWNLOADS_DIR / f"sc_{job_id}"
        temp_dir.mkdir(parents=True, exist_ok=True)
        loop = asyncio.get_running_loop()

        if SOUNDCLOUD_SHORT_PATTERN.search(url):
            resolved = await loop.run_in_executor(None, lambda: _resolve_redirect_sync(url))
            if resolved and 'soundcloud.com' in resolved.lower():
                url = resolved
                content_type, shortcode = parse_soundcloud_url(url)

        if content_type == 'soundcloud_collection':
            return DownloadResult(
                success=False,
                content_type='soundcloud',
                shortcode=shortcode,
                caption=None,
                error_message="در حال حاضر دانلود تک‌آهنگ ساندکلود پشتیبانی می‌شود.\n💡 لطفاً لینک مستقیم خود آهنگ را ارسال کنید.",
                temp_dir=temp_dir,
                non_retryable=True
            )

        direct, was_drm = await loop.run_in_executor(None, lambda: self._download_direct_sync(url, temp_dir))

        if direct:
            mp3_path: Path = direct["mp3_path"]
            meta = {
                "title": direct["title"],
                "artist": direct["artist"],
                "duration": direct["duration"] or 0,
                "cover_url": direct["cover_url"],
                "thumb_url": direct["cover_url"],
            }
            thumb_path, final_dur = await loop.run_in_executor(
                None, lambda: spotify_downloader._tag_mp3_and_save_cover_sync(mp3_path, meta, temp_dir)
            )
            pretty_name = re.sub(r'[\\/*?:"<>|]', '', f"{meta['artist']} - {meta['title']}.mp3")[:120] or "soundcloud.mp3"
            caption = f"☁️ {meta['title']}\n👤 {meta['artist']}"
            return DownloadResult(
                success=True,
                content_type='soundcloud',
                shortcode=shortcode,
                caption=caption,
                items=[DownloadedMedia(
                    media_type='audio',
                    file_path=mp3_path,
                    file_name=pretty_name,
                    file_size=mp3_path.stat().st_size,
                    caption=caption,
                    duration=final_dur,
                    thumbnail_path=thumb_path,
                    title=meta["title"],
                    performer=meta["artist"],
                )],
                temp_dir=temp_dir
            )

        # Tier 2: SoundCloud Go+ DRM track fallback -> resolve metadata via oEmbed and fetch via cookieless audio engine!
        meta = await loop.run_in_executor(None, lambda: self._fetch_oembed_meta_sync(url))
        if meta:
            logger.info(f"SoundCloud DRM/fallback triggered for: {meta['artist']} - {meta['title']}")
            return await spotify_downloader.download_by_metadata(
                meta=meta,
                shortcode=shortcode or job_id,
                content_type='soundcloud',
                temp_dir=temp_dir
            )

        return DownloadResult(
            success=False,
            content_type='soundcloud',
            shortcode=shortcode,
            caption=None,
            error_message="متأسفانه دانلود این آهنگ از ساندکلود ممکن نشد. ممکن است خصوصی یا حذف شده باشد.",
            temp_dir=temp_dir,
            non_retryable=True
        )


# ─────────────────────────────────────────────────────────────────
# 4. Reddit Downloader (100% Cookieless — Works even on VPS IPs!)
# ─────────────────────────────────────────────────────────────────

class RedditDownloader:
    def _download_image_resilient_sync(self, img_url: str, dest: Path) -> bool:
        """Downloads Reddit images directly, falling back to public image proxy if i.redd.it blocks VPS IP."""
        if _download_http_file_sync(img_url, dest, timeout=20):
            return True
        # Fallback for datacenter 403 on i.redd.it / preview.redd.it
        proxy_url = f"https://wsrv.nl/?url={quote(img_url, safe='')}"
        return _download_http_file_sync(proxy_url, dest, timeout=25)

    def _merge_reddit_video_audio_sync(self, v_url: str, dest: Path, temp_dir: Path) -> bool:
        """Downloads v.redd.it video and merges its audio track via ffmpeg if present."""
        raw_v = temp_dir / "rd_vid_only.mp4"
        if not _download_http_file_sync(v_url, raw_v, timeout=45):
            return False
        # Derive audio URL candidates from v.redd.it video URL
        base = v_url.rsplit('/', 1)[0]
        raw_a = temp_dir / "rd_aud_only.mp4"
        has_audio = False
        for a_name in ("CMAF_AUDIO_128.mp4", "CMAF_AUDIO_64.mp4", "DASH_AUDIO_128.mp4", "DASH_audio.mp4", "audio"):
            if _download_http_file_sync(f"{base}/{a_name}", raw_a, timeout=20):
                has_audio = True
                break
        if not has_audio:
            raw_v.replace(dest)
            return True
        try:
            ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
            res = subprocess.run(
                [ffmpeg, "-y", "-i", str(raw_v), "-i", str(raw_a), "-c", "copy", "-shortest", str(dest)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=60
            )
            if res.returncode == 0 and dest.exists() and dest.stat().st_size > 10000:
                return True
        except Exception as e:
            logger.debug(f"Reddit ffmpeg merge error: {e}")
        raw_v.replace(dest)
        return True

    def _resolve_reddit_post_sync(self, url: str) -> Tuple[Optional[str], Optional[str]]:
        """Extracts (subreddit, post_id) even from /r/sub/s/share or redd.it short links."""
        m_c = REDDIT_COMMENTS_PATTERN.search(url)
        if m_c:
            return m_c.group(1), m_c.group(2)
        m_g = REDDIT_GALLERY_PATTERN.search(url)
        if m_g:
            return None, m_g.group(1)
        m_sh = REDDIT_SHORT_PATTERN.search(url)
        if m_sh and 'v.redd.it' not in url.lower():
            return None, m_sh.group(1)

        # Resolve /s/ share link or v.redd.it via vxreddit redirect (works even when reddit.com 403s VPS IP)
        test_urls = []
        if 'reddit.com' in url.lower():
            test_urls.append(re.sub(r'https?://[^/]+', 'https://vxreddit.com', url, count=1))
        test_urls.append(url)
        with curl_requests.Session(impersonate="chrome") as sess:
            for u in test_urls:
                try:
                    resp = sess.get(u, headers={"User-Agent": "TelegramBot"}, allow_redirects=True, timeout=12)
                    final_u = str(resp.url or "")
                    m = REDDIT_COMMENTS_PATTERN.search(final_u)
                    if m:
                        return m.group(1), m.group(2)
                    m_in_html = REDDIT_COMMENTS_PATTERN.search(resp.text or "")
                    if m_in_html:
                        return m_in_html.group(1), m_in_html.group(2)
                except Exception:
                    continue
        return None, None

    def _download_via_vxreddit_sync(self, sub: Optional[str], post_id: str, temp_dir: Path) -> Optional[Dict[str, Any]]:
        """Tier 1: Uses vxreddit.com to get pre-muxed MP4 video+audio or HD image without auth."""
        try:
            vx_url = (
                f"https://vxreddit.com/r/{sub}/comments/{post_id}/"
                if sub else f"https://vxreddit.com/comments/{post_id}/"
            )
            with curl_requests.Session(impersonate="chrome") as sess:
                resp = sess.get(vx_url, headers={"User-Agent": "TelegramBot"}, timeout=15, allow_redirects=True)
                if resp.status_code != 200 or not resp.text:
                    return None
                page = resp.text
                mt = re.search(r'property="og:title"[^>]+content="([^"]+)"', page)
                title = html.unescape(mt.group(1)).strip() if mt else ""

                # Check for muxed video URL
                mv = re.search(r'property="og:video(?::url)?"[^>]+content="([^"]+)"', page)
                if mv:
                    vid_url = html.unescape(mv.group(1))
                    dest = temp_dir / f"reddit_{post_id}.mp4"
                    limit_bytes = (2000 if settings.LOCAL_BOT_API_URL else 49) * 1024 * 1024
                    if _download_http_file_sync(vid_url, dest, timeout=60, max_bytes=limit_bytes):
                        return {
                            "caption": title,
                            "items": [{
                                "media_type": "video",
                                "file_path": dest,
                                "file_name": f"reddit_{post_id}.mp4",
                            }]
                        }

                # Check for image URL
                mi = re.search(r'property="og:image"[^>]+content="([^"]+)"', page)
                if mi:
                    img_url = html.unescape(mi.group(1))
                    if "redditstatic" not in img_url and "vxreddit" not in img_url.split("?")[0]:
                        raw_dest = temp_dir / f"reddit_{post_id}_tmp"
                        if self._download_image_resilient_sync(img_url, raw_dest):
                            ext = _ext_from_url_or_bytes(img_url, raw_dest.read_bytes()[:16], "jpg")
                            final_dest = temp_dir / f"reddit_{post_id}.{ext}"
                            raw_dest.replace(final_dest)
                            return {
                                "caption": title,
                                "items": [{
                                    "media_type": "photo",
                                    "file_path": final_dest,
                                    "file_name": f"reddit_{post_id}.{ext}",
                                }]
                            }
        except Exception as e:
            logger.debug(f"Reddit vxreddit tier failed: {e}")
        return None

    def _download_via_archive_api_sync(self, post_id: str, temp_dir: Path) -> Optional[Dict[str, Any]]:
        """Tier 2: Public Reddit metadata API (supports galleries, videos, and single images)."""
        try:
            with curl_requests.Session(impersonate="chrome") as sess:
                resp = sess.get(
                    "https://arctic-shift.photon-reddit.com/api/posts/ids",
                    params={"ids": post_id},
                    timeout=12
                )
                if resp.status_code != 200:
                    return None
                posts = resp.json().get("data") or []
                if not posts:
                    return None
                p = posts[0]
                title = (p.get("title") or "").strip()
                sub = p.get("subreddit") or ""
                caption = f"{title}\n\n👽 r/{sub}" if (title and sub) else title

                # Case A: Reddit Gallery (multiple images!)
                if p.get("is_gallery") and isinstance(p.get("media_metadata"), dict):
                    gallery_items = (p.get("gallery_data") or {}).get("items") or []
                    ordered_ids = [gi.get("media_id") for gi in gallery_items if gi.get("media_id")]
                    if not ordered_ids:
                        ordered_ids = list(p["media_metadata"].keys())
                    saved = []
                    for idx, mid in enumerate(ordered_ids[:15], 1):
                        m_info = p["media_metadata"].get(mid) or {}
                        src_url = (m_info.get("s") or {}).get("u") or (m_info.get("s") or {}).get("gif")
                        if not src_url:
                            continue
                        src_url = html.unescape(src_url)
                        raw_dest = temp_dir / f"rd_gal_{idx}_tmp"
                        if self._download_image_resilient_sync(src_url, raw_dest):
                            ext = _ext_from_url_or_bytes(src_url, raw_dest.read_bytes()[:16], "jpg")
                            final_dest = temp_dir / f"reddit_{post_id}_{idx}.{ext}"
                            raw_dest.replace(final_dest)
                            saved.append({
                                "media_type": "photo",
                                "file_path": final_dest,
                                "file_name": f"reddit_{post_id}_{idx}.{ext}",
                            })
                    if saved:
                        return {"caption": caption, "items": saved}

                # Case B: Hosted Reddit Video (v.redd.it + audio merge)
                rv = (p.get("secure_media") or p.get("media") or {}).get("reddit_video") or {}
                fb_url = rv.get("fallback_url")
                if fb_url:
                    dest = temp_dir / f"reddit_{post_id}.mp4"
                    if self._merge_reddit_video_audio_sync(fb_url, dest, temp_dir):
                        return {
                            "caption": caption,
                            "items": [{
                                "media_type": "video",
                                "file_path": dest,
                                "file_name": f"reddit_{post_id}.mp4",
                                "duration": rv.get("duration"),
                                "width": rv.get("width"),
                                "height": rv.get("height"),
                            }]
                        }

                # Case C: Direct image post
                post_url = p.get("url") or ""
                if any(post_url.lower().split("?")[0].endswith(ext) for ext in (".jpg", ".jpeg", ".png", ".webp", ".gif")):
                    raw_dest = temp_dir / f"reddit_{post_id}_tmp"
                    if self._download_image_resilient_sync(post_url, raw_dest):
                        ext = _ext_from_url_or_bytes(post_url, raw_dest.read_bytes()[:16], "jpg")
                        final_dest = temp_dir / f"reddit_{post_id}.{ext}"
                        raw_dest.replace(final_dest)
                        return {
                            "caption": caption,
                            "items": [{
                                "media_type": "photo",
                                "file_path": final_dest,
                                "file_name": f"reddit_{post_id}.{ext}",
                            }]
                        }
        except Exception as e:
            logger.debug(f"Reddit archive API tier failed: {e}")
        return None

    async def download(self, url: str):
        from bot.downloader.instagram import DownloadResult, DownloadedMedia

        _, shortcode = parse_reddit_url(url)
        job_id = uuid.uuid4().hex[:10]
        temp_dir = settings.DOWNLOADS_DIR / f"rd_{job_id}"
        temp_dir.mkdir(parents=True, exist_ok=True)
        loop = asyncio.get_running_loop()

        sub, post_id = await loop.run_in_executor(None, lambda: self._resolve_reddit_post_sync(url))
        if not post_id:
            return DownloadResult(
                success=False,
                content_type='reddit',
                shortcode=shortcode,
                caption=None,
                error_message="لینک ردیت قابل شناسایی نبود. لطفاً لینک مستقیم پست را ارسال کنید.",
                temp_dir=temp_dir,
                non_retryable=True
            )

        shortcode = post_id
        # Prefer archive API for gallery URLs so all slides are downloaded, else vxreddit first for instant muxed MP4
        is_gallery_hint = "/gallery/" in url.lower()
        data = None
        if is_gallery_hint:
            data = await loop.run_in_executor(None, lambda: self._download_via_archive_api_sync(post_id, temp_dir))
            if not data:
                data = await loop.run_in_executor(None, lambda: self._download_via_vxreddit_sync(sub, post_id, temp_dir))
        else:
            data = await loop.run_in_executor(None, lambda: self._download_via_vxreddit_sync(sub, post_id, temp_dir))
            if not data:
                data = await loop.run_in_executor(None, lambda: self._download_via_archive_api_sync(post_id, temp_dir))

        if not data or not data.get("items"):
            return DownloadResult(
                success=False,
                content_type='reddit',
                shortcode=shortcode,
                caption=None,
                error_message="رسانه قابل دانلودی در این پست ردیت یافت نشد (ممکن است پست صرفاً متنی، حذف‌شده یا محدود به اکانت باشد).",
                temp_dir=temp_dir,
                non_retryable=True
            )

        items: List[DownloadedMedia] = []
        for it in data["items"]:
            p: Path = it["file_path"]
            items.append(DownloadedMedia(
                media_type=it["media_type"],
                file_path=p,
                file_name=it["file_name"],
                file_size=p.stat().st_size,
                caption=data.get("caption") or None,
                duration=it.get("duration"),
                width=it.get("width"),
                height=it.get("height"),
            ))

        return DownloadResult(
            success=True,
            content_type='reddit',
            shortcode=shortcode,
            caption=data.get("caption") or None,
            items=items,
            temp_dir=temp_dir
        )


tiktok_downloader = TikTokDownloader()
pinterest_downloader = PinterestDownloader()
soundcloud_downloader = SoundCloudDownloader()
reddit_downloader = RedditDownloader()
