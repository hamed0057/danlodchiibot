import asyncio
import json
import logging
import re
import unicodedata
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

import imageio_ffmpeg
import yt_dlp
from curl_cffi import requests as curl_requests
from mutagen.id3 import APIC, TIT2, TPE1
from mutagen.mp3 import MP3

from bot.config import settings

logger = logging.getLogger(__name__)


class _SilentYdlLogger:
    def debug(self, msg):
        pass

    def warning(self, msg):
        pass

    def error(self, msg):
        pass

SPOTIFY_URL_PATTERN = re.compile(
    r'(https?://(?:open\.spotify\.com/(?:intl-[a-z]{2}/)?(?:track|album|playlist)/[a-zA-Z0-9]+|spotify\.link/[a-zA-Z0-9]+)(?:\?[^\s]*)?)',
    re.IGNORECASE
)
SPOTIFY_TRACK_PATTERN = re.compile(
    r'open\.spotify\.com/(?:intl-[a-z]{2}/)?track/([a-zA-Z0-9]+)',
    re.IGNORECASE
)
SPOTIFY_COLLECTION_PATTERN = re.compile(
    r'open\.spotify\.com/(?:intl-[a-z]{2}/)?(album|playlist)/([a-zA-Z0-9]+)',
    re.IGNORECASE
)
SPOTIFY_SHORT_PATTERN = re.compile(
    r'spotify\.link/([a-zA-Z0-9]+)',
    re.IGNORECASE
)

_STOP_WORDS = {
    'official', 'video', 'audio', 'music', 'clip', 'klip', 'lyric', 'lyrics',
    'yeni', 'hd', '4k', 'mp3', 'feat', 'ft', 'the', 'and', 'prod', 'by', 'full',
    'original', 'version', 'song', 'track', 'hq'
}
_BAD_VARIANT_TERMS = {
    'remix', 'remake', 'slowed', 'reverb', 'cover', 'karaoke', 'instrumental',
    'nightcore', 'live', 'konsert', 'concert', '8d', 'sped', 'mashup',
    'parody', 'acoustic', 'piano', 'guitar', 'violin', 'tutorial', 'reaction',
    'tiktok', 'bass boosted', 'extended'
}


def extract_spotify_url(text: str) -> Optional[str]:
    """Finds and returns the first Spotify URL in text."""
    if not text:
        return None
    m = SPOTIFY_URL_PATTERN.search(text)
    if not m:
        return None
    url = m.group(0).strip()
    url = re.sub(r'[\)\]\>,\.;"\']+$', '', url)
    return url


def parse_spotify_url(url: str) -> Tuple[str, Optional[str]]:
    """
    Parses a Spotify URL and returns (content_type, id).
    Types: 'spotify' (track), 'spotify_short', 'spotify_collection', 'unknown'
    """
    if not url:
        return 'unknown', None
    clean = url.split('?')[0].rstrip('/')
    m_tr = SPOTIFY_TRACK_PATTERN.search(clean)
    if m_tr:
        return 'spotify', m_tr.group(1)
    m_sh = SPOTIFY_SHORT_PATTERN.search(clean)
    if m_sh:
        return 'spotify_short', m_sh.group(1)
    m_col = SPOTIFY_COLLECTION_PATTERN.search(clean)
    if m_col:
        return 'spotify_collection', f"{m_col.group(1)}:{m_col.group(2)}"
    return 'unknown', None


def _normalize_words(text: str) -> set:
    """Normalizes Latin/Azerbaijani/Turkish/Persian text for resilient matching."""
    t = (
        text.lower()
        .replace('ə', 'e')
        .replace('ı', 'i')
        .replace('ş', 's')
        .replace('ğ', 'g')
        .replace('ç', 'c')
        .replace('ö', 'o')
        .replace('ü', 'u')
        .replace('ي', 'ی')
        .replace('ك', 'ک')
    )
    t = unicodedata.normalize('NFKD', t)
    t = ''.join(ch for ch in t if not unicodedata.combining(ch))
    words = re.findall(r'[a-z0-9\u0600-\u06ff]{2,}', t)
    return {w for w in words if w not in _STOP_WORDS}


def _score_candidate(
    cand_title: str,
    cand_duration: float,
    target_title: str,
    target_artist: str,
    target_duration: int
) -> float:
    """Scores how closely an audio/video candidate matches the official Spotify track."""
    clean_target_title = re.sub(
        r'\s*[\(\[]\s*(?:feat|ft|with|featuring)\b[^\)\]]*[\)\]]',
        '',
        target_title,
        flags=re.IGNORECASE
    )
    cw = _normalize_words(cand_title)
    tw = _normalize_words(clean_target_title) or _normalize_words(target_title)
    aw = _normalize_words(target_artist)
    if not tw:
        return 0.0

    title_overlap = len(cw & tw) / len(tw)
    # Require strong title overlap so we never deliver a different song by the same artist
    if title_overlap < 0.5:
        return 0.0

    artist_overlap = (len(cw & aw) / len(aw)) if aw else 0.5

    cand_low = cand_title.lower()
    target_low = target_title.lower()
    penalty = 0.0
    for term in _BAD_VARIANT_TERMS:
        if term in cand_low and term not in target_low:
            penalty += 0.35

    dur_score = 0.5
    if target_duration > 0 and cand_duration and cand_duration > 0:
        dur_diff = abs(cand_duration - target_duration)
        if dur_diff > 65:
            return 0.0
        dur_score = max(0.0, 1.0 - (dur_diff / 65.0))

    return (title_overlap * 0.55) + (artist_overlap * 0.25) + (dur_score * 0.20) - penalty


class SpotifyDownloader:
    """
    100% Cookieless & Account-Free Spotify Track Downloader:
    1. Extracts exact Title, Artist, Duration, and HD Album Cover from public Spotify Embed.
    2. Finds the exact matching full track across cookieless audio/video engines
       (RuTube + SoundCloud non-DRM + Dailymotion + YouTube fallback) using strict
       title/artist/duration scoring and anti-remix filtering.
    3. Converts to crisp 192kbps MP3 with embedded official Spotify ID3 tags & album art.
    """

    def __init__(self):
        self.ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()

    def _get_proxies_dict(self) -> Optional[Dict[str, str]]:
        if settings.INSTAGRAM_PROXY:
            return {"http": settings.INSTAGRAM_PROXY, "https": settings.INSTAGRAM_PROXY}
        return None

    def _resolve_short_url_sync(self, url: str) -> str:
        try:
            with curl_requests.Session(impersonate="chrome") as sess:
                resp = sess.get(url, allow_redirects=True, timeout=15)
                if resp.url:
                    return str(resp.url)
        except Exception as e:
            logger.warning(f"Failed resolving short Spotify URL {url}: {e}")
        return url

    async def resolve_short_url(self, url: str) -> str:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, lambda: self._resolve_short_url_sync(url))

    def _fetch_metadata_sync(self, track_id: str) -> Optional[Dict[str, Any]]:
        """Fetches official track title, artists, duration, and HD cover art without any Spotify account."""
        try:
            with curl_requests.Session(impersonate="chrome") as sess:
                resp = sess.get(f"https://open.spotify.com/embed/track/{track_id}", timeout=15)
                if resp.status_code == 200 and resp.text:
                    m = re.search(
                        r'<script id="__NEXT_DATA__" type="application/json">(.+?)</script>',
                        resp.text
                    )
                    if m:
                        data = json.loads(m.group(1))
                        entity = (
                            data.get("props", {})
                            .get("pageProps", {})
                            .get("state", {})
                            .get("data", {})
                            .get("entity", {})
                        )
                        title = (entity.get("name") or entity.get("title") or "").strip()
                        artists_list = [
                            a.get("name").strip()
                            for a in (entity.get("artists") or [])
                            if isinstance(a, dict) and a.get("name")
                        ]
                        artist = ", ".join(artists_list)
                        dur_ms = entity.get("duration") or 0
                        duration_sec = int(round(dur_ms / 1000)) if dur_ms else 0

                        imgs = (entity.get("visualIdentity") or {}).get("image") or []
                        cover_url = None
                        thumb_url = None
                        if imgs:
                            # Prefer largest cover image (typically 640x640) for MP3 ID3 art
                            best_img = max(
                                imgs,
                                key=lambda im: (int(im.get("maxWidth") or 0) * int(im.get("maxHeight") or 0))
                            )
                            cover_url = best_img.get("url") or imgs[-1].get("url")
                            # Telegram send_audio thumbnail requires <= 320x320 JPEG (Spotify provides 300x300)
                            tg_imgs = [
                                im for im in imgs
                                if 0 < int(im.get("maxWidth") or 0) <= 320 and 0 < int(im.get("maxHeight") or 0) <= 320
                            ]
                            if tg_imgs:
                                best_tg = max(
                                    tg_imgs,
                                    key=lambda im: (int(im.get("maxWidth") or 0) * int(im.get("maxHeight") or 0))
                                )
                                thumb_url = best_tg.get("url")
                            else:
                                thumb_url = cover_url

                        if title:
                            return {
                                "track_id": track_id,
                                "title": title,
                                "artist": artist or "Unknown Artist",
                                "primary_artist": artists_list[0] if artists_list else (artist or ""),
                                "duration": duration_sec,
                                "cover_url": cover_url,
                                "thumb_url": thumb_url or cover_url,
                            }

                # Fallback: Spotify public oEmbed endpoint (no auth required)
                oe = sess.get(
                    f"https://open.spotify.com/oembed?url=https://open.spotify.com/track/{track_id}",
                    timeout=12
                )
                if oe.status_code == 200:
                    od = oe.json()
                    raw_title = (od.get("title") or "").strip()
                    if raw_title:
                        return {
                            "track_id": track_id,
                            "title": raw_title,
                            "artist": "Spotify",
                            "primary_artist": "",
                            "duration": 0,
                            "cover_url": od.get("thumbnail_url"),
                        }
        except Exception as e:
            logger.warning(f"Failed fetching Spotify metadata for {track_id}: {e}")
        return None

    def _search_rutube_sync(self, meta: Dict[str, Any]) -> Optional[Tuple[float, str, str]]:
        """Searches RuTube public API (no account, no DRM, no bot-wall)."""
        title = meta["title"]
        artist = meta["artist"]
        primary = meta["primary_artist"]
        dur = meta["duration"]

        queries = []
        if primary:
            queries.append(f"{primary} {title}")
        if artist and artist != primary:
            queries.append(f"{artist} {title}")
        # ASCII-folded variant helps for Azeri/Turkish diacritics (ə, ş, ö, ü)
        ascii_q = " ".join(_normalize_words(f"{primary} {title}"))
        if ascii_q and ascii_q not in queries:
            queries.append(ascii_q)

        best_score = 0.0
        best_url = None
        best_label = None

        try:
            with curl_requests.Session(impersonate="chrome") as sess:
                for q in queries[:2]:
                    resp = sess.get(
                        f"https://rutube.ru/api/search/video/?query={quote(q)}&format=json",
                        timeout=12
                    )
                    if resp.status_code != 200:
                        continue
                    results = (resp.json().get("results") or [])[:12]
                    for item in results:
                        cand_title = item.get("title") or ""
                        cand_dur = item.get("duration") or 0
                        v_url = item.get("video_url")
                        if not v_url:
                            continue
                        sc = _score_candidate(cand_title, cand_dur, title, artist, dur)
                        if sc > best_score:
                            best_score = sc
                            best_url = v_url
                            best_label = f"RuTube: {cand_title}"
                    if best_score >= 0.88:
                        break
        except Exception as e:
            logger.debug(f"RuTube search error: {e}")

        if best_url and best_score >= 0.55:
            return best_score, best_url, best_label or "RuTube"
        return None

    def _search_soundcloud_sync(self, meta: Dict[str, Any]) -> Optional[Tuple[float, str, str]]:
        """Searches SoundCloud non-DRM audio tracks via yt-dlp (no account)."""
        title = meta["title"]
        artist = meta["artist"]
        primary = meta["primary_artist"]
        dur = meta["duration"]
        query = f"{primary or artist} {title}".strip()

        best_score = 0.0
        best_url = None
        best_label = None

        opts = {
            'quiet': True,
            'no_warnings': True,
            'noprogress': True,
            'logger': _SilentYdlLogger(),
            'skip_download': True,
            'ignoreerrors': True,
            'format': 'bestaudio/best',
            'socket_timeout': 15,
        }
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(f"scsearch5:{query}", download=False)
                for entry in (info.get("entries") or []):
                    if not entry or not entry.get("url"):
                        continue
                    cand_title = f"{entry.get('title') or ''} {entry.get('uploader') or ''}"
                    cand_dur = entry.get("duration") or 0
                    w_url = entry.get("webpage_url") or entry.get("url")
                    if not w_url:
                        continue
                    sc = _score_candidate(cand_title, cand_dur, title, artist, dur)
                    if sc > best_score:
                        best_score = sc
                        best_url = w_url
                        best_label = f"SoundCloud: {entry.get('title')}"
        except Exception as e:
            logger.debug(f"SoundCloud search error: {e}")

        if best_url and best_score >= 0.55:
            return best_score, best_url, best_label or "SoundCloud"
        return None

    def _search_dailymotion_sync(self, meta: Dict[str, Any]) -> Optional[Tuple[float, str, str]]:
        """Searches Dailymotion public API (no account)."""
        title = meta["title"]
        artist = meta["artist"]
        primary = meta["primary_artist"]
        dur = meta["duration"]
        query = f"{primary or artist} {title}".strip()

        best_score = 0.0
        best_url = None
        best_label = None

        try:
            with curl_requests.Session(impersonate="chrome") as sess:
                resp = sess.get(
                    f"https://api.dailymotion.com/videos?search={quote(query)}&fields=id,title,duration,url&limit=10",
                    timeout=10
                )
                if resp.status_code == 200:
                    for item in (resp.json().get("list") or []):
                        cand_title = item.get("title") or ""
                        cand_dur = item.get("duration") or 0
                        v_url = item.get("url")
                        if not v_url:
                            continue
                        sc = _score_candidate(cand_title, cand_dur, title, artist, dur)
                        if sc > best_score:
                            best_score = sc
                            best_url = v_url
                            best_label = f"Dailymotion: {cand_title}"
        except Exception as e:
            logger.debug(f"Dailymotion search error: {e}")

        if best_url and best_score >= 0.55:
            return best_score, best_url, best_label or "Dailymotion"
        return None

    def _search_youtube_sync(self, meta: Dict[str, Any]) -> Optional[Tuple[float, str, str]]:
        """Last-resort YouTube search (works when server has a clean non-flagged IP or proxy)."""
        title = meta["title"]
        artist = meta["artist"]
        primary = meta["primary_artist"]
        dur = meta["duration"]
        query = f"{primary or artist} {title} official audio".strip()

        opts = {
            'quiet': True,
            'no_warnings': True,
            'noprogress': True,
            'logger': _SilentYdlLogger(),
            'extract_flat': True,
            'skip_download': True,
            'socket_timeout': 15,
        }
        best_score = 0.0
        best_url = None
        best_label = None
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(f"ytsearch5:{query}", download=False)
                for entry in (info.get("entries") or []):
                    if not entry:
                        continue
                    cand_title = entry.get("title") or ""
                    cand_dur = entry.get("duration") or 0
                    v_url = entry.get("url") or (f"https://www.youtube.com/watch?v={entry['id']}" if entry.get("id") else None)
                    if not v_url:
                        continue
                    sc = _score_candidate(cand_title, cand_dur, title, artist, dur)
                    if sc > best_score:
                        best_score = sc
                        best_url = v_url
                        best_label = f"YouTube: {cand_title}"
        except Exception as e:
            logger.debug(f"YouTube search error: {e}")

        if best_url and best_score >= 0.55:
            return best_score, best_url, best_label or "YouTube"
        return None

    def _download_audio_as_mp3_sync(
        self,
        source_url: str,
        temp_dir: Path,
        file_stem: str
    ) -> Optional[Path]:
        """Downloads audio efficiently (lightest stream with good audio) and converts to 192k MP3."""
        out_tmpl = str(temp_dir / f"{file_stem}.%(ext)s")
        # For video-only-muxed HLS sources (like RuTube), worst[acodec!=none] grabs 144p/240p (~8MB)
        # instead of 1080p (~85MB) while preserving clean AAC audio! For audio-only sources (SoundCloud),
        # bestaudio grabs the audio stream directly.
        ydl_opts = {
            'format': 'bestaudio[vcodec=none]/worst[acodec!=none]/bestaudio/best',
            'outtmpl': out_tmpl,
            'ffmpeg_location': self.ffmpeg_exe,
            'quiet': True,
            'no_warnings': True,
            'noprogress': True,
            'logger': _SilentYdlLogger(),
            'retries': 2,
            'socket_timeout': 30,
            'postprocessors': [{
                'key': 'FFmpegExtractAudio',
                'preferredcodec': 'mp3',
                'preferredquality': '192',
            }],
        }
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.extract_info(source_url, download=True)
            mp3_path = temp_dir / f"{file_stem}.mp3"
            if mp3_path.exists() and mp3_path.stat().st_size > 20000:
                return mp3_path
            # Fallback glob in case yt-dlp adjusted stem
            for cand in temp_dir.glob("*.mp3"):
                if cand.stat().st_size > 20000:
                    return cand
        except Exception as e:
            logger.warning(f"Audio download failed from {source_url}: {e}")
        return None

    def _tag_mp3_and_save_cover_sync(
        self,
        mp3_path: Path,
        meta: Dict[str, Any],
        temp_dir: Path
    ) -> Tuple[Optional[Path], Optional[int]]:
        """Embeds Spotify Title, Artist, and HD Cover Art into MP3 ID3 tags and saves thumbnail JPG."""
        thumb_path: Optional[Path] = None
        duration_int: Optional[int] = meta.get("duration") or None
        cover_bytes: Optional[bytes] = None

        if meta.get("cover_url") or meta.get("thumb_url"):
            try:
                with curl_requests.Session(impersonate="chrome") as sess:
                    if meta.get("cover_url"):
                        cr = sess.get(meta["cover_url"], timeout=15)
                        if cr.status_code == 200 and len(cr.content) > 1000:
                            cover_bytes = cr.content
                    t_url = meta.get("thumb_url")
                    if t_url and t_url != meta.get("cover_url"):
                        tr = sess.get(t_url, timeout=12)
                        if tr.status_code == 200 and 1000 < len(tr.content) <= 200_000:
                            thumb_path = temp_dir / "cover.jpg"
                            thumb_path.write_bytes(tr.content)
                    if not thumb_path and cover_bytes and len(cover_bytes) <= 200_000:
                        thumb_path = temp_dir / "cover.jpg"
                        thumb_path.write_bytes(cover_bytes)
            except Exception as e:
                logger.debug(f"Cover download skipped: {e}")

        try:
            audio = MP3(str(mp3_path))
            if audio.info and audio.info.length:
                duration_int = int(round(audio.info.length))
            if audio.tags is None:
                audio.add_tags()
            audio.tags.add(TIT2(encoding=3, text=meta["title"]))
            audio.tags.add(TPE1(encoding=3, text=meta["artist"]))
            if cover_bytes:
                audio.tags.add(APIC(
                    encoding=3,
                    mime='image/jpeg',
                    type=3,
                    desc='Cover',
                    data=cover_bytes
                ))
            audio.save()
        except Exception as e:
            logger.warning(f"Failed writing ID3 tags to {mp3_path.name}: {e}")

        return thumb_path, duration_int

    async def download(self, url: str):
        """Downloads a Spotify track as a tagged MP3 with official cover art (100% cookieless)."""
        from bot.downloader.instagram import DownloadResult, DownloadedMedia

        content_type, item_id = parse_spotify_url(url)
        if content_type == 'spotify_short':
            resolved = await self.resolve_short_url(url)
            if resolved and resolved != url:
                url = resolved
                content_type, item_id = parse_spotify_url(url)

        job_id = uuid.uuid4().hex[:10]
        temp_dir = settings.DOWNLOADS_DIR / f"sp_{job_id}"
        temp_dir.mkdir(parents=True, exist_ok=True)

        if content_type == 'spotify_collection':
            return DownloadResult(
                success=False,
                content_type='spotify',
                shortcode=item_id,
                caption=None,
                error_message="در حال حاضر دانلود تک‌آهنگ اسپاتیفای پشتیبانی می‌شود.\n💡 لطفاً لینک خود آهنگ (open.spotify.com/track/...) را ارسال کنید.",
                temp_dir=temp_dir,
                non_retryable=True
            )

        if content_type != 'spotify' or not item_id:
            return DownloadResult(
                success=False,
                content_type='spotify',
                shortcode=None,
                caption=None,
                error_message="لینک اسپاتیفای نامعتبر است. لطفاً لینک مستقیم آهنگ را ارسال کنید.",
                temp_dir=temp_dir,
                non_retryable=True
            )

        loop = asyncio.get_running_loop()
        meta = await loop.run_in_executor(None, lambda: self._fetch_metadata_sync(item_id))
        if not meta:
            return DownloadResult(
                success=False,
                content_type='spotify',
                shortcode=item_id,
                caption=None,
                error_message="اطلاعات این آهنگ در اسپاتیفای یافت نشد. لطفاً از صحت لینک اطمینان حاصل کنید.",
                temp_dir=temp_dir,
                non_retryable=True
            )

        logger.info(f"Spotify track resolved: {meta['artist']} - {meta['title']} ({meta['duration']}s)")
        return await self.download_by_metadata(
            meta=meta,
            shortcode=item_id,
            content_type='spotify',
            temp_dir=temp_dir
        )

    def _search_itunes_sync(self, query: str, limit: int = 5) -> List[Dict[str, Any]]:
        """Fast (~0.3s) cookieless music catalog search via public iTunes API for inline search."""
        results: List[Dict[str, Any]] = []
        try:
            with curl_requests.Session(impersonate="chrome") as sess:
                resp = sess.get(
                    "https://itunes.apple.com/search",
                    params={"term": query, "media": "music", "entity": "song", "limit": limit},
                    timeout=6
                )
                if resp.status_code == 200:
                    for item in resp.json().get("results", []):
                        tid = item.get("trackId")
                        title = (item.get("trackName") or "").strip()
                        artist = (item.get("artistName") or "").strip()
                        if not tid or not title:
                            continue
                        art100 = item.get("artworkUrl100") or ""
                        cover_hd = art100.replace("100x100bb", "600x600bb") if art100 else None
                        thumb_300 = art100.replace("100x100bb", "300x300bb") if art100 else None
                        dur_ms = item.get("trackTimeMillis") or 0
                        results.append({
                            "track_id": str(tid),
                            "title": title,
                            "artist": artist or "Unknown Artist",
                            "primary_artist": artist.split(",")[0].split("&")[0].strip() if artist else "",
                            "duration": int(round(dur_ms / 1000)) if dur_ms else 0,
                            "cover_url": cover_hd,
                            "thumb_url": thumb_300 or art100 or None,
                            "album": (item.get("collectionName") or "").strip(),
                        })
        except Exception as e:
            logger.debug(f"iTunes catalog search error: {e}")
        return results

    async def search_music_catalog(self, query: str, limit: int = 5) -> List[Dict[str, Any]]:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, lambda: self._search_itunes_sync(query, limit=limit))

    def _lookup_itunes_sync(self, track_id: str) -> Optional[Dict[str, Any]]:
        try:
            with curl_requests.Session(impersonate="chrome") as sess:
                resp = sess.get("https://itunes.apple.com/lookup", params={"id": track_id}, timeout=8)
                if resp.status_code == 200:
                    items = resp.json().get("results") or []
                    if items:
                        item = items[0]
                        title = (item.get("trackName") or "").strip()
                        artist = (item.get("artistName") or "").strip()
                        if title:
                            art100 = item.get("artworkUrl100") or ""
                            dur_ms = item.get("trackTimeMillis") or 0
                            return {
                                "track_id": str(track_id),
                                "title": title,
                                "artist": artist or "Unknown Artist",
                                "primary_artist": artist.split(",")[0].split("&")[0].strip() if artist else "",
                                "duration": int(round(dur_ms / 1000)) if dur_ms else 0,
                                "cover_url": art100.replace("100x100bb", "600x600bb") if art100 else None,
                                "thumb_url": art100.replace("100x100bb", "300x300bb") if art100 else None,
                            }
        except Exception as e:
            logger.warning(f"Failed catalog lookup for track {track_id}: {e}")
        return None

    async def download_catalog_track(self, track_id: str):
        """Downloads a track selected from inline music search by catalog ID."""
        from bot.downloader.instagram import DownloadResult
        job_id = uuid.uuid4().hex[:10]
        temp_dir = settings.DOWNLOADS_DIR / f"mu_{job_id}"
        temp_dir.mkdir(parents=True, exist_ok=True)
        loop = asyncio.get_running_loop()
        meta = await loop.run_in_executor(None, lambda: self._lookup_itunes_sync(track_id))
        if not meta:
            return DownloadResult(
                success=False,
                content_type='spotify',
                shortcode=f"mu_{track_id}",
                caption=None,
                error_message="اطلاعات این آهنگ یافت نشد.",
                temp_dir=temp_dir,
                non_retryable=True
            )
        return await self.download_by_metadata(
            meta=meta,
            shortcode=f"mu_{track_id}",
            content_type='spotify',
            temp_dir=temp_dir
        )

    async def download_by_metadata(
        self,
        meta: Dict[str, Any],
        shortcode: str,
        content_type: str = 'spotify',
        temp_dir: Optional[Path] = None
    ):
        """Shared cookieless audio resolver + 192k MP3 converter + ID3/cover tagger."""
        from bot.downloader.instagram import DownloadResult, DownloadedMedia

        if temp_dir is None:
            job_id = uuid.uuid4().hex[:10]
            temp_dir = settings.DOWNLOADS_DIR / f"sp_{job_id}"
            temp_dir.mkdir(parents=True, exist_ok=True)

        loop = asyncio.get_running_loop()

        # Run RuTube and SoundCloud searches in parallel, then rank best match!
        rt_task = loop.run_in_executor(None, lambda: self._search_rutube_sync(meta))
        sc_task = loop.run_in_executor(None, lambda: self._search_soundcloud_sync(meta))
        rt_res, sc_res = await asyncio.gather(rt_task, sc_task)

        candidates: List[Tuple[float, str, str]] = []
        if rt_res:
            candidates.append(rt_res)
        if sc_res:
            candidates.append(sc_res)

        # If neither reached high confidence, also try Dailymotion & YouTube
        top_score = max((c[0] for c in candidates), default=0.0)
        if top_score < 0.80:
            dm_res = await loop.run_in_executor(None, lambda: self._search_dailymotion_sync(meta))
            if dm_res:
                candidates.append(dm_res)
        if not candidates or max(c[0] for c in candidates) < 0.70:
            yt_res = await loop.run_in_executor(None, lambda: self._search_youtube_sync(meta))
            if yt_res:
                candidates.append(yt_res)

        # Sort candidates by highest match score first
        candidates.sort(key=lambda c: c[0], reverse=True)

        safe_stem = re.sub(r'[^a-zA-Z0-9]+', '_', f"{meta.get('primary_artist', '')}_{meta['title']}")[:60].strip('_') or f"track_{shortcode}"
        mp3_path: Optional[Path] = None
        used_source = ""

        for score, cand_url, cand_label in candidates:
            logger.info(f"Trying audio candidate (score={score:.2f}): {cand_label}")
            mp3_path = await loop.run_in_executor(
                None, lambda u=cand_url: self._download_audio_as_mp3_sync(u, temp_dir, safe_stem)
            )
            if mp3_path and mp3_path.exists():
                used_source = cand_label
                break

        if not mp3_path or not mp3_path.exists():
            return DownloadResult(
                success=False,
                content_type=content_type,
                shortcode=shortcode,
                caption=None,
                error_message=f"متأسفانه فایل صوتی کامل آهنگ «{meta['title']}» از {meta['artist']} یافت نشد.",
                temp_dir=temp_dir,
                non_retryable=True
            )

        thumb_path, final_dur = await loop.run_in_executor(
            None, lambda: self._tag_mp3_and_save_cover_sync(mp3_path, meta, temp_dir)
        )

        # Nice clean filename for Telegram
        pretty_name = f"{meta['artist']} - {meta['title']}.mp3"
        pretty_name = re.sub(r'[\\/*?:"<>|]', '', pretty_name)[:120] or f"{shortcode}.mp3"

        caption = f"🎵 {meta['title']}\n👤 {meta['artist']}"
        logger.info(f"Audio track SUCCESS ({used_source}): {pretty_name} ({mp3_path.stat().st_size} bytes)")

        return DownloadResult(
            success=True,
            content_type=content_type,
            shortcode=shortcode,
            caption=caption,
            items=[
                DownloadedMedia(
                    media_type='audio',
                    file_path=mp3_path,
                    file_name=pretty_name,
                    file_size=mp3_path.stat().st_size,
                    caption=caption,
                    duration=final_dur,
                    thumbnail_path=thumb_path,
                    title=meta['title'],
                    performer=meta['artist'],
                )
            ],
            temp_dir=temp_dir
        )


spotify_downloader = SpotifyDownloader()
