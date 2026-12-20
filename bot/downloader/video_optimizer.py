import asyncio
import logging
import re
import subprocess
from pathlib import Path
from typing import Optional

import imageio_ffmpeg

logger = logging.getLogger(__name__)

# Telegram standard Bot API upload cap is 50 MiB (use 48.5 MiB safety margin)
TELEGRAM_MAX_STANDARD_BYTES = int(48.5 * 1024 * 1024)
# Target slightly lower so container overhead never pushes file over 50 MiB
TARGET_COMPRESSED_BYTES = int(44.0 * 1024 * 1024)


def _probe_duration_sync(ffmpeg_bin: str, video_path: Path) -> Optional[float]:
    """Reads video duration in seconds via ffmpeg stderr output (no ffprobe binary required)."""
    try:
        proc = subprocess.run(
            [ffmpeg_bin, "-i", str(video_path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            timeout=15,
            errors="ignore",
        )
        m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", proc.stderr or "")
        if m:
            hrs, mins, secs = int(m.group(1)), int(m.group(2)), float(m.group(3))
            return hrs * 3600 + mins * 60 + secs
    except Exception as e:
        logger.debug(f"Duration probe failed for {video_path.name}: {e}")
    return None


def _compress_video_sync(
    input_path: Path,
    known_duration: Optional[float] = None,
    target_bytes: int = TARGET_COMPRESSED_BYTES,
    max_bytes: int = TELEGRAM_MAX_STANDARD_BYTES,
) -> Optional[Path]:
    """
    Compresses an oversized MP4 video cleanly under Telegram's 50 MB Bot API limit
    using libx264 + AAC with automatic bitrate and resolution scaling.
    Returns path to compressed file, or None if compression failed / stayed oversized.
    """
    if not input_path.exists():
        return None

    ffmpeg_bin = imageio_ffmpeg.get_ffmpeg_exe()
    duration = known_duration if (known_duration and known_duration > 1) else _probe_duration_sync(ffmpeg_bin, input_path)
    if not duration or duration <= 0:
        logger.warning(f"Cannot compress {input_path.name}: unknown duration.")
        return None

    output_path = input_path.with_name(f"{input_path.stem}_tg48.mp4")

    # Try up to 2 passes (first balanced ~44MB, then tighter ~38MB if slightly over)
    for attempt_target in (target_bytes, int(target_bytes * 0.84)):
        total_kbps = int((attempt_target * 8) / duration / 1000)
        audio_kbps = 96 if total_kbps > 500 else (64 if total_kbps > 260 else 48)
        video_kbps = max(140, total_kbps - audio_kbps)
        max_rate = int(video_kbps * 1.15)
        buf_size = int(video_kbps * 2.0)

        # Smart resolution cap so limited bitrate stays crisp instead of blocky
        if video_kbps < 450:
            scale_filter = "scale='min(640,iw)':-2"
        elif video_kbps < 950:
            scale_filter = "scale='min(854,iw)':-2"
        else:
            scale_filter = "scale='min(1280,iw)':-2"

        cmd = [
            ffmpeg_bin,
            "-y",
            "-i", str(input_path),
            "-vf", scale_filter,
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-b:v", f"{video_kbps}k",
            "-maxrate", f"{max_rate}k",
            "-bufsize", f"{buf_size}k",
            "-movflags", "+faststart",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac",
            "-b:a", f"{audio_kbps}k",
            "-ac", "2",
            str(output_path),
        ]

        try:
            logger.info(
                f"Auto-compressing {input_path.name} ({input_path.stat().st_size / (1024 * 1024):.1f}MB, "
                f"{duration:.0f}s) -> target v={video_kbps}k a={audio_kbps}k..."
            )
            proc = subprocess.run(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=240,
            )
            if proc.returncode == 0 and output_path.exists():
                out_size = output_path.stat().st_size
                if 10_000 < out_size <= max_bytes:
                    logger.info(
                        f"Compression OK: {input_path.name} -> {out_size / (1024 * 1024):.1f}MB"
                    )
                    return output_path
                logger.warning(
                    f"Compressed file still too large ({out_size / (1024 * 1024):.1f}MB), retrying tighter..."
                )
        except Exception as e:
            logger.warning(f"Video compression error on {input_path.name}: {e}")
            break

    output_path.unlink(missing_ok=True)
    return None


async def compress_video_under_limit(
    input_path: Path,
    known_duration: Optional[float] = None,
    target_bytes: int = TARGET_COMPRESSED_BYTES,
    max_bytes: int = TELEGRAM_MAX_STANDARD_BYTES,
) -> Optional[Path]:
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        None,
        lambda: _compress_video_sync(input_path, known_duration, target_bytes, max_bytes),
    )
