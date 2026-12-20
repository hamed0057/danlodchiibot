import enum
import time
import uuid
from dataclasses import dataclass, field
from typing import Optional, List

class JobStatus(str, enum.Enum):
    QUEUED = "QUEUED"
    DOWNLOADING = "DOWNLOADING"
    SENDING = "SENDING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"

@dataclass
class DownloadJob:
    job_id: str
    user_id: int
    chat_id: int
    url: str
    content_type: str
    shortcode: Optional[str]
    download_db_id: int
    status: JobStatus = JobStatus.QUEUED
    status_message_id: Optional[int] = None
    retries: int = 0
    created_at: float = field(default_factory=time.time)
    started_at: Optional[float] = None
    error_message: Optional[str] = None
    is_group: bool = False
    media_format: str = "video"  # "video" | "audio" | "both"
    quota_cost: int = 1
    target_story_ids: Optional[List[str]] = None
    send_as_file: bool = False
    include_caption: bool = True
    clean_mode: bool = False
    show_buttons: bool = True

    @classmethod
    def create(
        cls,
        user_id: int,
        chat_id: int,
        url: str,
        content_type: str,
        shortcode: Optional[str],
        download_db_id: int,
        is_group: bool = False,
        media_format: str = "video",
        quota_cost: int = 1,
        target_story_ids: Optional[List[str]] = None,
        send_as_file: bool = False,
        include_caption: bool = True,
        clean_mode: bool = False,
        show_buttons: bool = True
    ) -> "DownloadJob":
        return cls(
            job_id=uuid.uuid4().hex[:12],
            user_id=user_id,
            chat_id=chat_id,
            url=url,
            content_type=content_type,
            shortcode=shortcode,
            download_db_id=download_db_id,
            status=JobStatus.QUEUED,
            created_at=time.time(),
            is_group=is_group,
            media_format=media_format,
            quota_cost=quota_cost,
            target_story_ids=target_story_ids,
            send_as_file=send_as_file,
            include_caption=include_caption,
            clean_mode=clean_mode,
            show_buttons=show_buttons
        )
