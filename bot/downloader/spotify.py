import asyncio
import concurrent.futures
import difflib
import json
import logging
import re
import subprocess
import unicodedata
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, unquote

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
    'original', 'version', 'song', 'track', 'hq', '320', '128', 'download',
    'دانلود', 'آهنگ', 'اهنگ', 'موزیک', 'ترانه', 'با', 'کیفیت', 'جدید', 'قدیمی', 'از'
}
_BAD_VARIANT_TERMS = {
    'remix', 'remake', 'slowed', 'reverb', 'cover', 'karaoke', 'instrumental',
    'nightcore', 'live', 'konsert', 'concert', '8d', 'sped', 'mashup',
    'parody', 'acoustic', 'piano', 'guitar', 'violin', 'tutorial', 'reaction',
    'tiktok', 'bass boosted', 'extended', 'کارائوکه', 'ریمیکس', 'بی کلام', 'کنسرت'
}

_WP_MP3_ARCHIVES = (
    "https://ahoramusics.ir",
    "https://music-fa.com",
    "https://musictag.ir",
    "https://rozmusic.com",
    "https://sakhamusic.ir",
)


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
        .replace('آ', 'ا')
        .replace('أ', 'ا')
        .replace('إ', 'ا')
        .replace('ة', 'ه')
        .replace('\u200c', ' ')
    )
    t = unicodedata.normalize('NFKD', t)
    t = ''.join(ch for ch in t if not unicodedata.combining(ch))
    words = re.findall(r'[a-z0-9\u0600-\u06ff]{2,}', t)
    return {w for w in words if w not in _STOP_WORDS}


def _phonetic_fold(word: str) -> str:
    """Folds common Finglish / transliteration spelling variations (e.g. Boloughe/Bologhe, Amadeham/Amadeam, Ghesseye/Gheseh)."""
    if not word or any('\u0600' <= ch <= '\u06ff' for ch in word):
        return word
    w = word.lower()
    w = re.sub(r'ou|oo|ow', 'u', w)
    w = re.sub(r'gh|q', 'g', w)
    w = w.replace('kh', 'x').replace('ph', 'f').replace('ck', 'k')
    w = re.sub(r'ey|ay|ei', 'i', w)
    w = re.sub(r'aa+', 'a', w)
    w = re.sub(r'([a-z])\1+', r'\1', w)
    if len(w) > 3 and w.endswith('eh'):
        w = w[:-1]
    if len(w) > 3 and w.endswith('ah'):
        w = w[:-1]
    return w


def _fuzzy_word_overlap(target_words: set, cand_words: set) -> float:
    """Computes word overlap tolerant to minor transliteration & spelling differences."""
    if not target_words or not cand_words:
        return 0.0
    cand_folded = [_phonetic_fold(w) for w in cand_words]
    total = 0.0
    for tw in target_words:
        if tw in cand_words:
            total += 1.0
            continue
        tf = _phonetic_fold(tw)
        if tf in cand_folded:
            total += 0.95
            continue
        # Fuzzy similarity for longer words (avoids false positives on tiny 2-3 char tokens)
        if len(tf) >= 4:
            best_r = 0.0
            for cf in cand_folded:
                if len(cf) < 4:
                    continue
                if abs(len(tf) - len(cf)) > 3:
                    continue
                r = difflib.SequenceMatcher(None, tf, cf).ratio()
                if r > best_r:
                    best_r = r
            if best_r >= 0.78:
                total += best_r * 0.92
    return min(1.0, total / len(target_words))


def _score_candidate(
    cand_title: str,
    cand_duration: float,
    target_title: str,
    target_artist: str,
    target_duration: int,
    require_artist: bool = False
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

    title_overlap = _fuzzy_word_overlap(tw, cw)
    # Require strong title overlap so we never deliver a different song by the same artist
    if title_overlap < 0.55:
        return 0.0

    artist_overlap = _fuzzy_word_overlap(aw, cw) if aw else 0.5
    if require_artist and aw and artist_overlap < 0.45:
        return 0.0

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


def _extract_persian_phrase(text: str) -> Optional[str]:
    """Extracts a meaningful Persian phrase from a mixed-language title (e.g. 'Dariush - Shaghayegh | داریوش - شقایق')."""
    chunks = re.findall(r'[\u0600-\u06ff]{2,}', text or '')
    cleaned = [w for w in chunks if w not in _STOP_WORDS]
    if len(cleaned) >= 2:
        return " ".join(cleaned[:5])
    return None


class SpotifyDownloader:
    """
    100% Cookieless & Account-Free Spotify & Music Downloader:
    1. Extracts exact Title, Artist, Duration, and HD Album Cover from public Spotify Embed.
    2. Runs parallel multi-engine discovery across direct 320kbps MP3 archives, RuTube,
       SoundCloud (non-DRM), Aparat, Dailymotion, Audius, and YouTube fallback — enhanced
       with phonetic/fuzzy Finglish matching and automatic Persian script title discovery.
    3. Delivers high-bitrate MP3 with embedded official Spotify ID3 tags & HD cover art.
    """

    def __init__(self):
        self.ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()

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
                            best_img = max(
                                imgs,
                                key=lambda im: (int(im.get("maxWidth") or 0) * int(im.get("maxHeight") or 0))
                            )
                            cover_url = best_img.get("url") or imgs[-1].get("url")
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
                            "thumb_url": od.get("thumbnail_url"),
                        }
        except Exception as e:
            logger.warning(f"Failed fetching Spotify metadata for {track_id}: {e}")
        return None

    # ── Candidate tuple format: (score, kind, url, label)
    # kind: 'direct_mp3' | 'direct_video' | 'ytdlp'

    def _search_direct_mp3_archives_sync(
        self,
        meta: Dict[str, Any],
        extra_fa_query: Optional[str] = None
    ) -> Optional[Tuple[float, str, str, str]]:
        """Searches fast public WP-JSON MP3 archives (supports both single-track & full artist collections)."""
        title = meta["title"]
        artist = meta["artist"]
        primary = meta.get("primary_artist") or artist
        dur = meta.get("duration") or 0

        queries = []
        if extra_fa_query:
            queries.append(extra_fa_query)
        if primary and title:
            queries.append(f"{primary} {title}")
        if title:
            queries.append(title)
        if primary and primary not in queries:
            queries.append(primary.split()[0])

        def _probe_site(site: str) -> Optional[Tuple[float, str, str, str]]:
            best: Optional[Tuple[float, str, str, str]] = None
            try:
                with curl_requests.Session(impersonate="chrome") as sess:
                    for q in queries[:3]:
                        resp = sess.get(
                            f"{site}/wp-json/wp/v2/posts",
                            params={"search": q, "per_page": 4},
                            timeout=6
                        )
                        if resp.status_code != 200 or not resp.text.strip().startswith("["):
                            continue
                        for post in resp.json():
                            post_title = re.sub(r'<[^>]+>', '', (post.get("title") or {}).get("rendered") or "")
                            content = (post.get("content") or {}).get("rendered") or ""
                            mp3_urls = list(dict.fromkeys(re.findall(r'https?://[^"\'\s<>\\]+\.mp3', content, re.IGNORECASE)))
                            if not mp3_urls:
                                continue
                            # Prefer 320kbps links over 128kbps links when multiple exist for same song
                            mp3_urls.sort(key=lambda u: ("320" in u or "128" not in u), reverse=True)
                            is_collection = len(mp3_urls) > 4
                            for u in mp3_urls:
                                fname = unquote(u).rsplit("/", 1)[-1]
                                fname_clean = re.sub(r'\.mp3$', '', fname, flags=re.IGNORECASE)
                                fname_clean = re.sub(r'[_\-\.%20]+', ' ', fname_clean)
                                # For artist collection posts (100+ songs), score against filename ONLY so other songs don't match post title
                                cand_text = fname_clean if is_collection else f"{fname_clean} {post_title}"
                                sc_en = _score_candidate(cand_text, 0, title, artist, dur, require_artist=True)
                                sc_fa = 0.0
                                if extra_fa_query:
                                    # When Persian script query matched a single-track Persian post
                                    if not is_collection:
                                        fa_words = _normalize_words(extra_fa_query)
                                        post_words = _normalize_words(post_title)
                                        if fa_words and len(fa_words & post_words) / len(fa_words) >= 0.7:
                                            sc_fa = 0.86
                                sc = max(sc_en, sc_fa)
                                # Small bonus for 320kbps direct MP3 (zero transcoding, instant download)
                                if sc >= 0.62 and "128" not in u:
                                    sc = min(1.0, sc + 0.05)
                                if sc >= 0.62 and (best is None or sc > best[0]):
                                    best = (sc, "direct_mp3", u, f"Archive MP3: {fname_clean[:50]}")
                        if best and best[0] >= 0.88:
                            break
            except Exception as e:
                logger.debug(f"MP3 archive probe failed ({site}): {e}")
            return best

        best_overall: Optional[Tuple[float, str, str, str]] = None
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(_WP_MP3_ARCHIVES)) as ex:
            futs = [ex.submit(_probe_site, site) for site in _WP_MP3_ARCHIVES]
            for fut in concurrent.futures.as_completed(futs):
                res = fut.result()
                if res and (best_overall is None or res[0] > best_overall[0]):
                    best_overall = res
        return best_overall

    def _search_rutube_sync(self, meta: Dict[str, Any]) -> Optional[Tuple[float, str, str, str]]:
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
                        timeout=10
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

        if best_url and best_score >= 0.58:
            return best_score, "ytdlp", best_url, best_label or "RuTube"
        return None

    def _search_soundcloud_sync(self, meta: Dict[str, Any]) -> Optional[Tuple[float, str, str, str]]:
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
            'socket_timeout': 12,
        }
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(f"scsearch6:{query}", download=False)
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

        if best_url and best_score >= 0.58:
            return best_score, "ytdlp", best_url, best_label or "SoundCloud"
        return None

    def _search_aparat_sync(
        self,
        meta: Dict[str, Any],
        extra_fa_query: Optional[str] = None
    ) -> Optional[Tuple[float, str, str, str]]:
        """Searches Aparat public JSON API (huge Persian/Pop music library, direct MP4 link)."""
        title = meta["title"]
        artist = meta["artist"]
        primary = meta.get("primary_artist") or artist
        dur = meta.get("duration") or 0

        queries = []
        if extra_fa_query:
            queries.append(extra_fa_query)
        queries.append(f"{primary} {title}".strip())

        best_score = 0.0
        best_uid = None
        best_label = None

        try:
            with curl_requests.Session(impersonate="chrome") as sess:
                for q in queries[:2]:
                    resp = sess.get(f"https://www.aparat.com/etc/api/videoBySearch/text/{quote(q)}", timeout=8)
                    if resp.status_code != 200:
                        continue
                    for v in (resp.json().get("videobysearch") or [])[:10]:
                        cand_title = v.get("title") or ""
                        cand_dur = int(v.get("duration") or 0)
                        uid = v.get("uid")
                        if not uid:
                            continue
                        sc = _score_candidate(cand_title, cand_dur, title, artist, dur, require_artist=True)
                        if extra_fa_query:
                            fa_words = _normalize_words(extra_fa_query)
                            cw = _normalize_words(cand_title)
                            if fa_words and len(fa_words & cw) / len(fa_words) >= 0.7:
                                dur_ok = (not dur or not cand_dur or abs(cand_dur - dur) <= 65)
                                if dur_ok:
                                    sc = max(sc, 0.84)
                        if sc > best_score:
                            best_score = sc
                            best_uid = uid
                            best_label = f"Aparat: {cand_title[:50]}"
                    if best_score >= 0.82:
                        break

                if best_uid and best_score >= 0.62:
                    rv = sess.get(f"https://www.aparat.com/etc/api/video/videohash/{best_uid}", timeout=8)
                    if rv.status_code == 200:
                        file_link = (rv.json().get("video") or {}).get("file_link")
                        if file_link:
                            return best_score, "direct_video", file_link, best_label or "Aparat"
        except Exception as e:
            logger.debug(f"Aparat search error: {e}")
        return None

    def _search_audius_sync(self, meta: Dict[str, Any]) -> Optional[Tuple[float, str, str, str]]:
        """Searches Audius open decentralized music API (direct MP3 stream, zero auth)."""
        title = meta["title"]
        artist = meta["artist"]
        primary = meta.get("primary_artist") or artist
        dur = meta.get("duration") or 0
        query = f"{primary} {title}".strip()

        best_score = 0.0
        best_url = None
        best_label = None
        try:
            with curl_requests.Session(impersonate="chrome") as sess:
                resp = sess.get(
                    "https://discoveryprovider.audius.co/v1/tracks/search",
                    params={"query": query, "app_name": "danlodchii"},
                    timeout=7
                )
                if resp.status_code == 200:
                    for item in (resp.json().get("data") or [])[:8]:
                        tid = item.get("id")
                        cand_title = f"{item.get('title') or ''} {(item.get('user') or {}).get('name') or ''}"
                        cand_dur = item.get("duration") or 0
                        if not tid:
                            continue
                        sc = _score_candidate(cand_title, cand_dur, title, artist, dur, require_artist=True)
                        if sc > best_score:
                            best_score = sc
                            best_url = f"https://discoveryprovider.audius.co/v1/tracks/{tid}/stream?app_name=danlodchii"
                            best_label = f"Audius: {item.get('title')}"
        except Exception as e:
            logger.debug(f"Audius search error: {e}")
        if best_url and best_score >= 0.65:
            return best_score, "direct_mp3", best_url, best_label or "Audius"
        return None

    def _search_dailymotion_sync(self, meta: Dict[str, Any]) -> Optional[Tuple[float, str, str, str]]:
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
                    timeout=8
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

        if best_url and best_score >= 0.58:
            return best_score, "ytdlp", best_url, best_label or "Dailymotion"
        return None

    def _search_youtube_and_harvest_fa_sync(
        self,
        meta: Dict[str, Any]
    ) -> Tuple[Optional[Tuple[float, str, str, str]], Optional[str]]:
        """
        Searches YouTube flat metadata (never IP-blocked):
        1. Returns best YouTube candidate (downloadable on clean IPs or with proxy).
        2. Harvests any Persian script title from matching uploads to feed Persian MP3 archives & Aparat!
        """
        title = meta["title"]
        artist = meta["artist"]
        primary = meta["primary_artist"]
        dur = meta["duration"]
        query = f"{primary or artist} {title}".strip()

        opts = {
            'quiet': True,
            'no_warnings': True,
            'noprogress': True,
            'logger': _SilentYdlLogger(),
            'extract_flat': True,
            'skip_download': True,
            'socket_timeout': 12,
        }
        best_score = 0.0
        best_url = None
        best_label = None
        fa_phrase: Optional[str] = None
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(f"ytsearch6:{query}", download=False)
                for entry in (info.get("entries") or []):
                    if not entry:
                        continue
                    cand_title = entry.get("title") or ""
                    cand_dur = entry.get("duration") or 0
                    v_url = entry.get("url") or (f"https://www.youtube.com/watch?v={entry['id']}" if entry.get("id") else None)
                    if not fa_phrase and (not dur or not cand_dur or abs(cand_dur - dur) <= 65):
                        extracted = _extract_persian_phrase(cand_title)
                        if extracted:
                            fa_phrase = extracted
                    if not v_url:
                        continue
                    sc = _score_candidate(cand_title, cand_dur, title, artist, dur)
                    if sc > best_score:
                        best_score = sc
                        best_url = v_url
                        best_label = f"YouTube: {cand_title}"
        except Exception as e:
            logger.debug(f"YouTube search error: {e}")

        yt_cand = (best_score, "ytdlp", best_url, best_label or "YouTube") if (best_url and best_score >= 0.58) else None
        return yt_cand, fa_phrase

    def _download_direct_mp3_sync(
        self,
        mp3_url: str,
        temp_dir: Path,
        file_stem: str,
        expected_duration: int = 0
    ) -> Optional[Path]:
        """Downloads a direct MP3 file cleanly and validates it is real full-length audio."""
        dest = temp_dir / f"{file_stem}.mp3"
        try:
            with curl_requests.Session(impersonate="chrome") as sess:
                resp = sess.get(mp3_url, timeout=45, allow_redirects=True)
                if resp.status_code != 200 or len(resp.content) < 100_000:
                    return None
                ct = (resp.headers.get("content-type") or "").lower()
                if "text/html" in ct:
                    return None
                dest.write_bytes(resp.content)
            # Validate MP3 duration against Spotify official duration if known
            try:
                audio = MP3(str(dest))
                if expected_duration > 0 and audio.info and audio.info.length:
                    if abs(audio.info.length - expected_duration) > 75:
                        logger.info(
                            f"Rejected direct MP3 due to duration mismatch: {audio.info.length:.0f}s vs {expected_duration}s"
                        )
                        dest.unlink(missing_ok=True)
                        return None
            except Exception:
                pass
            return dest
        except Exception as e:
            logger.debug(f"Direct MP3 download failed ({mp3_url[:70]}): {e}")
            dest.unlink(missing_ok=True)
            return None

    def _download_direct_video_to_mp3_sync(
        self,
        video_url: str,
        temp_dir: Path,
        file_stem: str
    ) -> Optional[Path]:
        """Downloads a direct MP4 stream (e.g. Aparat) and extracts crisp 192k MP3 via ffmpeg."""
        raw_vid = temp_dir / f"{file_stem}_src.mp4"
        dest = temp_dir / f"{file_stem}.mp3"
        try:
            with curl_requests.Session(impersonate="chrome") as sess:
                resp = sess.get(video_url, timeout=50, allow_redirects=True)
                if resp.status_code != 200 or len(resp.content) < 50_000:
                    return None
                raw_vid.write_bytes(resp.content)
            res = subprocess.run(
                [self.ffmpeg_exe, "-y", "-i", str(raw_vid), "-vn", "-ab", "192k", "-ar", "44100", str(dest)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=60
            )
            raw_vid.unlink(missing_ok=True)
            if res.returncode == 0 and dest.exists() and dest.stat().st_size > 20000:
                return dest
        except Exception as e:
            logger.debug(f"Direct video->MP3 failed: {e}")
        return None

    def _download_audio_as_mp3_sync(
        self,
        source_url: str,
        temp_dir: Path,
        file_stem: str
    ) -> Optional[Path]:
        """Downloads audio efficiently via yt-dlp and converts to 192k MP3."""
        out_tmpl = str(temp_dir / f"{file_stem}.%(ext)s")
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
        if settings.INSTAGRAM_PROXY and ("youtube.com" in source_url or "youtu.be" in source_url):
            ydl_opts['proxy'] = settings.INSTAGRAM_PROXY

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.extract_info(source_url, download=True)
            mp3_path = temp_dir / f"{file_stem}.mp3"
            if mp3_path.exists() and mp3_path.stat().st_size > 20000:
                return mp3_path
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
        """Embeds Spotify Title, Artist, and HD Cover Art into MP3 ID3 tags and saves <=320px thumbnail JPG."""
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
            audio.tags.delall("TIT2")
            audio.tags.delall("TPE1")
            audio.tags.delall("APIC")
            audio.tags.delall("COMM")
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
        from bot.downloader.instagram import DownloadResult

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
        """Fast (~0.25s) cookieless music catalog search for inline music search."""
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
            logger.debug(f"Music catalog search error: {e}")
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
        """Multi-engine cookieless audio resolver + MP3 converter + ID3/cover tagger."""
        from bot.downloader.instagram import DownloadResult, DownloadedMedia

        if temp_dir is None:
            job_id = uuid.uuid4().hex[:10]
            temp_dir = settings.DOWNLOADS_DIR / f"sp_{job_id}"
            temp_dir.mkdir(parents=True, exist_ok=True)

        loop = asyncio.get_running_loop()

        # Wave 1 (Parallel): Direct 320k MP3 Archives + RuTube + SoundCloud!
        arch_task = loop.run_in_executor(None, lambda: self._search_direct_mp3_archives_sync(meta))
        rt_task = loop.run_in_executor(None, lambda: self._search_rutube_sync(meta))
        sc_task = loop.run_in_executor(None, lambda: self._search_soundcloud_sync(meta))
        arch_res, rt_res, sc_res = await asyncio.gather(arch_task, rt_task, sc_task)

        candidates: List[Tuple[float, str, str, str]] = [
            c for c in (arch_res, rt_res, sc_res) if c is not None
        ]

        # Wave 2 (Parallel fallback if Wave 1 didn't hit high confidence):
        # Dailymotion + Audius + YouTube metadata/Persian-script harvester!
        top_score = max((c[0] for c in candidates), default=0.0)
        if top_score < 0.80:
            dm_task = loop.run_in_executor(None, lambda: self._search_dailymotion_sync(meta))
            au_task = loop.run_in_executor(None, lambda: self._search_audius_sync(meta))
            yt_task = loop.run_in_executor(None, lambda: self._search_youtube_and_harvest_fa_sync(meta))
            dm_res, au_res, (yt_res, fa_phrase) = await asyncio.gather(dm_task, au_task, yt_task)
            for c in (dm_res, au_res):
                if c:
                    candidates.append(c)

            # Wave 3: If still low confidence, also search Aparat + Persian MP3 Archives with harvested Persian script!
            if max((c[0] for c in candidates), default=0.0) < 0.78:
                ap_task = loop.run_in_executor(None, lambda: self._search_aparat_sync(meta, extra_fa_query=fa_phrase))
                tasks = [ap_task]
                if fa_phrase:
                    logger.info(f"Harvested Persian script title for expanded lookup: {fa_phrase}")
                    tasks.append(
                        loop.run_in_executor(None, lambda: self._search_direct_mp3_archives_sync(meta, extra_fa_query=fa_phrase))
                    )
                extra_results = await asyncio.gather(*tasks)
                for c in extra_results:
                    if c:
                        candidates.append(c)

            if yt_res:
                candidates.append(yt_res)

        # Sort best-scoring candidates first (tie-break: prefer fast direct_mp3!)
        kind_priority = {"direct_mp3": 2, "direct_video": 1, "ytdlp": 0}
        candidates.sort(key=lambda c: (round(c[0], 2), kind_priority.get(c[1], 0)), reverse=True)

        safe_stem = re.sub(r'[^a-zA-Z0-9]+', '_', f"{meta.get('primary_artist', '')}_{meta['title']}")[:60].strip('_') or f"track_{shortcode}"
        mp3_path: Optional[Path] = None
        used_source = ""
        expected_dur = meta.get("duration") or 0

        for score, kind, cand_url, cand_label in candidates:
            logger.info(f"Trying audio candidate (score={score:.2f}, kind={kind}): {cand_label}")
            if kind == "direct_mp3":
                mp3_path = await loop.run_in_executor(
                    None, lambda u=cand_url: self._download_direct_mp3_sync(u, temp_dir, safe_stem, expected_dur)
                )
            elif kind == "direct_video":
                mp3_path = await loop.run_in_executor(
                    None, lambda u=cand_url: self._download_direct_video_to_mp3_sync(u, temp_dir, safe_stem)
                )
            else:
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
