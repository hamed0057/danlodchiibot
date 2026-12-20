from pathlib import Path
from typing import List, Optional
from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent

class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(BASE_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore"
    )

    BOT_TOKEN: str = ""
    ADMIN_IDS: str = ""
    BOT_USERNAME: str = ""

    DATABASE_URL: str = f"sqlite+aiosqlite:///{BASE_DIR / 'data' / 'bot.db'}"

    MAX_CONCURRENT_DOWNLOADS: int = 5
    DOWNLOAD_TIMEOUT_SECONDS: int = 180
    MAX_JOB_RETRIES: int = 2

    DEFAULT_DAILY_QUOTA: int = 5
    DEFAULT_REFERRAL_REWARD: int = 10  # Each referral permanently adds +10 to daily quota limit
    DAILY_RESET_HOUR: int = 0  # 00:00 UTC/Server time
    FREE_REPEAT_DOWNLOADS_SAME_DAY: bool = True  # Re-downloading the same media on the same day costs 0 quota

    CACHE_TTL_SECONDS: int = 259200  # 3 days
    STORY_CACHE_TTL_SECONDS: int = 1800  # 30 minutes for stories cache
    STORY_QUOTA_COST: int = 2  # Story viewing/downloading consumes 2 quota units
    MAX_STORY_PROFILES_PER_DAY: int = 3  # Max distinct Instagram profiles a user can view stories of per day
    STORY_MONITOR_QUOTA_COST: int = 5  # Quota cost to activate monitoring for a profile
    MAX_MONITORED_PROFILES_PER_USER: int = 2  # Max simultaneous profiles a user can monitor
    STORY_MONITOR_INTERVAL_SECONDS: int = 600  # Check for new stories every 10 minutes
    ANTI_BAN_MIN_JITTER: float = 3.0  # 3 to 8 seconds delay between requests
    ANTI_BAN_MAX_JITTER: float = 8.0

    INSTAGRAM_PROXY: Optional[str] = None
    INSTAGRAM_COOKIES_PATH: Optional[str] = None
    ALLOW_GROUP_DOWNLOADS: bool = True
    LOCAL_BOT_API_URL: Optional[str] = None  # e.g., http://localhost:8081 for Local Bot API Server (up to 2GB uploads)
    TELEGRAM_API_ID: str = ""
    TELEGRAM_API_HASH: str = ""

    # Directories
    DATA_DIR: Path = BASE_DIR / "data"
    DOWNLOADS_DIR: Path = BASE_DIR / "data" / "downloads"
    COOKIES_DIR: Path = BASE_DIR / "data" / "cookies"

    @property
    def admin_id_list(self) -> List[int]:
        res = []
        for item in self.ADMIN_IDS.split(","):
            cleaned = item.strip()
            if cleaned.isdigit():
                res.append(int(cleaned))
        return res

    def is_admin(self, user_id: int) -> bool:
        return user_id in self.admin_id_list

settings = Settings()

# Ensure directories exist
settings.DATA_DIR.mkdir(parents=True, exist_ok=True)
settings.DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
settings.COOKIES_DIR.mkdir(parents=True, exist_ok=True)
