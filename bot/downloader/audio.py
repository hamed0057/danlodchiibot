import asyncio
from pathlib import Path
from typing import Optional
import imageio_ffmpeg
from mutagen.easyid3 import EasyID3
from mutagen.mp3 import MP3

async def extract_audio_from_video(video_path: Path, output_mp3_path: Optional[Path] = None) -> Optional[Path]:
    """
    Extracts the audio track from a video file and converts it to MP3 using ffmpeg.
    Adds basic ID3 tags for a clean experience.
    """
    if not video_path.exists():
        return None

    if output_mp3_path is None:
        output_mp3_path = video_path.with_suffix(".mp3")

    ffmpeg_bin = imageio_ffmpeg.get_ffmpeg_exe()

    cmd = [
        ffmpeg_bin,
        "-y",               # Overwrite output
        "-i", str(video_path),
        "-vn",              # No video
        "-acodec", "libmp3lame",
        "-ab", "192k",
        "-ar", "44100",
        str(output_mp3_path)
    ]

    process = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE
    )
    stdout, stderr = await process.communicate()

    if process.returncode != 0 or not output_mp3_path.exists():
        return None

    # Tag audio
    try:
        try:
            audio = EasyID3(str(output_mp3_path))
        except Exception:
            audio_file = MP3(str(output_mp3_path))
            audio_file.add_tags()
            audio = EasyID3(str(output_mp3_path))
        from bot.config import settings
        bot_user = settings.BOT_USERNAME
        audio['title'] = "Instagram Audio"
        audio['artist'] = f"دانلودچی | @{bot_user}" if bot_user else "دانلودچی"
        audio.save()
    except Exception:
        pass

    return output_mp3_path
