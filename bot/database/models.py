import datetime
from sqlalchemy import BigInteger, Boolean, Column, DateTime, Integer, String, Text, ForeignKey
from sqlalchemy.orm import declarative_base, relationship

Base = declarative_base()

def utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)

class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, autoincrement=True)
    telegram_id = Column(BigInteger, unique=True, nullable=False, index=True)
    username = Column(String(255), nullable=True, index=True)
    first_name = Column(String(255), nullable=True)
    last_name = Column(String(255), nullable=True)
    
    join_date = Column(DateTime, default=utc_now, nullable=False)
    last_active = Column(DateTime, default=utc_now, onupdate=utc_now)
    
    # Quotas
    daily_quota = Column(Integer, default=5, nullable=False)
    referral_quota = Column(Integer, default=0, nullable=False)
    bonus_quota = Column(Integer, default=0, nullable=False)
    
    total_downloads = Column(Integer, default=0, nullable=False)
    failed_downloads = Column(Integer, default=0, nullable=False)
    
    # Referral tracking
    referrer_id = Column(BigInteger, nullable=True, index=True)  # Who invited this user
    
    is_blocked = Column(Boolean, default=False, nullable=False, index=True)
    is_exempt_from_force_join = Column(Boolean, default=False, nullable=False, index=True)
    daily_reset_date = Column(String(10), nullable=True)  # Format: YYYY-MM-DD to track daily reset

    # User Preferences / Settings
    send_as_file = Column(Boolean, default=False, nullable=False)
    include_caption = Column(Boolean, default=True, nullable=False)
    default_format = Column(String(20), default="video", nullable=False)

    # Relationships
    downloads = relationship("Download", back_populates="user", cascade="all, delete-orphan")
    support_tickets = relationship("SupportTicket", back_populates="user", cascade="all, delete-orphan")

    def __repr__(self):
        return f"<User tg_id={self.telegram_id} username={self.username}>"


class Download(Base):
    __tablename__ = "downloads"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(BigInteger, ForeignKey("users.telegram_id", ondelete="CASCADE"), nullable=False, index=True)
    chat_id = Column(BigInteger, nullable=False)
    
    url = Column(Text, nullable=False)
    shortcode = Column(String(100), nullable=True, index=True)
    content_type = Column(String(50), nullable=False)  # reel, post, story, profile, carousel, audio, highlight
    caption = Column(Text, nullable=True)  # Clean Instagram caption for copy/extract
    
    file_id = Column(Text, nullable=True)  # Telegram file_id if cached/sent
    file_size = Column(BigInteger, default=0)
    
    status = Column(String(30), default="QUEUED", index=True)  # QUEUED, DOWNLOADING, COMPLETED, FAILED
    error_message = Column(Text, nullable=True)
    
    created_at = Column(DateTime, default=utc_now, index=True)
    completed_at = Column(DateTime, nullable=True)

    user = relationship("User", back_populates="downloads")


class MediaCache(Base):
    __tablename__ = "media_cache"

    id = Column(Integer, primary_key=True, autoincrement=True)
    cache_key = Column(String(255), unique=True, nullable=False, index=True)  # shortcode or url_hash
    content_type = Column(String(50), nullable=False)  # reel, post, story, profile, carousel
    
    # JSON list of items: [{'type': 'video'/'photo'/'audio', 'file_id': 'xxx', 'file_name': '...', 'size': 123}]
    media_data_json = Column(Text, nullable=False)
    caption = Column(Text, nullable=True)
    audio_file_id = Column(String(255), nullable=True)  # Cached extracted MP3 file_id
    
    created_at = Column(DateTime, default=utc_now)
    expires_at = Column(DateTime, nullable=True, index=True)
    access_count = Column(Integer, default=1)


class Referral(Base):
    __tablename__ = "referrals"

    id = Column(Integer, primary_key=True, autoincrement=True)
    referrer_id = Column(BigInteger, nullable=False, index=True)
    invited_id = Column(BigInteger, unique=True, nullable=False, index=True)
    reward_points = Column(Integer, default=5, nullable=False)
    created_at = Column(DateTime, default=utc_now)
    is_valid = Column(Boolean, default=True)


class Group(Base):
    __tablename__ = "groups"

    id = Column(Integer, primary_key=True, autoincrement=True)
    group_id = Column(BigInteger, unique=True, nullable=False, index=True)
    title = Column(String(255), nullable=True)
    is_active = Column(Boolean, default=True, index=True)
    clean_mode = Column(Boolean, default=True, nullable=False)
    show_buttons = Column(Boolean, default=False, nullable=False)
    joined_at = Column(DateTime, default=utc_now)
    download_count = Column(Integer, default=0)


class MandatoryChannel(Base):
    __tablename__ = "mandatory_channels"

    id = Column(Integer, primary_key=True, autoincrement=True)
    channel_id = Column(BigInteger, unique=True, nullable=False, index=True)
    username = Column(String(255), nullable=True)
    title = Column(String(255), nullable=False)
    invite_link = Column(String(255), nullable=False)
    is_active = Column(Boolean, default=True, index=True)
    created_at = Column(DateTime, default=utc_now)


class SupportTicket(Base):
    __tablename__ = "support_tickets"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(BigInteger, ForeignKey("users.telegram_id", ondelete="CASCADE"), nullable=False, index=True)
    message_id = Column(BigInteger, nullable=True)
    text = Column(Text, nullable=False)
    
    status = Column(String(30), default="OPEN", index=True)  # OPEN, ANSWERED, CLOSED
    admin_reply = Column(Text, nullable=True)
    replied_by = Column(BigInteger, nullable=True)
    
    created_at = Column(DateTime, default=utc_now, index=True)
    replied_at = Column(DateTime, nullable=True)

    user = relationship("User", back_populates="support_tickets")


class BroadcastJob(Base):
    __tablename__ = "broadcast_jobs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    admin_id = Column(BigInteger, nullable=False)
    message_type = Column(String(30), default="text")  # text, photo, video, document, forward
    content = Column(Text, nullable=True)  # text or caption
    media_file_id = Column(String(255), nullable=True)
    button_text = Column(String(255), nullable=True)
    button_url = Column(String(500), nullable=True)
    
    total_users = Column(Integer, default=0)
    sent_count = Column(Integer, default=0)
    failed_count = Column(Integer, default=0)
    
    status = Column(String(30), default="QUEUED", index=True)  # QUEUED, RUNNING, FINISHED, CANCELLED
    created_at = Column(DateTime, default=utc_now)


class SystemSetting(Base):
    __tablename__ = "system_settings"

    key = Column(String(100), primary_key=True)
    value = Column(Text, nullable=False)
    description = Column(String(255), nullable=True)
    updated_at = Column(DateTime, default=utc_now, onupdate=utc_now)


class AdminLog(Base):
    __tablename__ = "admin_logs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    admin_id = Column(BigInteger, nullable=False, index=True)
    action = Column(String(100), nullable=False)
    details = Column(Text, nullable=True)
    created_at = Column(DateTime, default=utc_now, index=True)


class ExemptionRequest(Base):
    __tablename__ = "exemption_requests"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(BigInteger, ForeignKey("users.telegram_id", ondelete="CASCADE"), nullable=False, index=True)
    reason = Column(String(255), default="500_channels_limit")
    status = Column(String(30), default="PENDING", index=True)  # PENDING, APPROVED, REJECTED
    reviewed_by = Column(BigInteger, nullable=True)
    created_at = Column(DateTime, default=utc_now, index=True)
    reviewed_at = Column(DateTime, nullable=True)

    user = relationship("User")


class StoryProfileView(Base):
    __tablename__ = "story_profile_views"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(BigInteger, ForeignKey("users.telegram_id", ondelete="CASCADE"), nullable=False, index=True)
    target_username = Column(String(255), nullable=False, index=True)
    view_date = Column(String(10), nullable=False, index=True)  # YYYY-MM-DD
    created_at = Column(DateTime, default=utc_now, index=True)

    user = relationship("User")


class ArchivedMedia(Base):
    __tablename__ = "archived_media"

    id = Column(Integer, primary_key=True, autoincrement=True)
    cache_key = Column(String(255), unique=True, nullable=False, index=True)
    content_type = Column(String(50), nullable=False)
    platform = Column(String(50), nullable=True, index=True)

    primary_channel_id = Column(BigInteger, nullable=True)
    primary_message_ids_json = Column(Text, nullable=True)  # JSON list[int]
    backup_channel_id = Column(BigInteger, nullable=True)
    backup_message_ids_json = Column(Text, nullable=True)   # JSON list[int]

    media_data_json = Column(Text, nullable=False)          # JSON list[{'type','file_id','file_name','file_size',...}]
    caption = Column(Text, nullable=True)
    audio_file_id = Column(String(255), nullable=True)
    total_size = Column(BigInteger, default=0)

    created_at = Column(DateTime, default=utc_now, index=True)


class StoryMonitor(Base):
    __tablename__ = "story_monitors"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(BigInteger, ForeignKey("users.telegram_id", ondelete="CASCADE"), nullable=False, index=True)
    target_username = Column(String(255), nullable=False, index=True)
    target_user_id = Column(String(100), nullable=True)
    last_story_ids = Column(Text, nullable=True)  # JSON string list of known story IDs
    last_story_count = Column(Integer, default=0)
    is_active = Column(Boolean, default=True, index=True)
    created_at = Column(DateTime, default=utc_now, index=True)
    last_checked_at = Column(DateTime, nullable=True)
    last_notified_at = Column(DateTime, nullable=True)

    user = relationship("User")
