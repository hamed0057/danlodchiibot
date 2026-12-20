import datetime
import json
from typing import List, Optional, Tuple, Dict, Any
from sqlalchemy import select, update, func, or_, and_, desc
from sqlalchemy.ext.asyncio import AsyncSession
from bot.database.models import (
    User, Download, MediaCache, Referral, Group,
    MandatoryChannel, SupportTicket, BroadcastJob, SystemSetting, AdminLog,
    ExemptionRequest, StoryProfileView, StoryMonitor, ArchivedMedia
)

def get_utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)

# -------------------------------------------------------------
# User Operations
# -------------------------------------------------------------
async def get_or_create_user(
    session: AsyncSession,
    telegram_id: int,
    username: Optional[str] = None,
    first_name: Optional[str] = None,
    last_name: Optional[str] = None,
    referrer_id: Optional[int] = None,
    default_daily_quota: int = 5
) -> Tuple[User, bool]:
    """Retrieve existing user or register a new user, returning (user, is_new)."""
    stmt = select(User).where(User.telegram_id == telegram_id)
    result = await session.execute(stmt)
    user = result.scalar_one_or_none()
    
    today_str = get_utc_now().strftime("%Y-%m-%d")
    
    if user:
        user.username = username
        user.first_name = first_name
        user.last_name = last_name
        user.last_active = get_utc_now()
        # Check daily reset
        if user.daily_reset_date != today_str:
            user.daily_quota = get_user_max_daily_quota(user, default_daily_quota)
            user.daily_reset_date = today_str
        await session.flush()
        return user, False
    
    # New user registration
    user = User(
        telegram_id=telegram_id,
        username=username,
        first_name=first_name,
        last_name=last_name,
        daily_quota=default_daily_quota,
        referral_quota=0,
        bonus_quota=0,
        referrer_id=referrer_id if (referrer_id and referrer_id != telegram_id) else None,
        daily_reset_date=today_str,
        join_date=get_utc_now(),
        last_active=get_utc_now()
    )
    session.add(user)
    await session.flush()
    return user, True


async def get_user_by_id(session: AsyncSession, telegram_id: int) -> Optional[User]:
    stmt = select(User).where(User.telegram_id == telegram_id)
    res = await session.execute(stmt)
    return res.scalar_one_or_none()


def get_user_max_daily_quota(user: User, default_daily_quota: int = 5, ref_count: Optional[int] = None) -> int:
    """
    Calculates user's maximum daily quota.
    Formula: default_daily_quota + permanent referral bonus + admin bonus quota.
    """
    from bot.config import settings
    if ref_count is not None:
        ref_bonus = ref_count * settings.DEFAULT_REFERRAL_REWARD
    else:
        ref_bonus = user.referral_quota or 0
    return max(default_daily_quota, default_daily_quota + ref_bonus + (user.bonus_quota or 0))


async def sync_user_referral_quota(session: AsyncSession, user: User) -> int:
    """Ensures user.referral_quota matches actual valid referrals in database."""
    from bot.config import settings
    ref_count, points = await get_referral_stats(session, user.telegram_id)
    expected = points if points > 0 else (ref_count * settings.DEFAULT_REFERRAL_REWARD)
    if user.referral_quota != expected:
        user.referral_quota = expected
        await session.flush()
    return ref_count


async def check_and_reset_daily_quota(session: AsyncSession, user: User, default_daily_quota: int = 5) -> bool:
    today_str = get_utc_now().strftime("%Y-%m-%d")
    if user.daily_reset_date != today_str:
        await sync_user_referral_quota(session, user)
        user.daily_quota = get_user_max_daily_quota(user, default_daily_quota)
        user.daily_reset_date = today_str
        return True
    return False


async def check_user_has_quota(
    session: AsyncSession,
    telegram_id: int,
    amount: int = 1,
    default_daily: int = 5
) -> bool:
    """Checks whether user has enough quota without consuming it yet."""
    user = await get_user_by_id(session, telegram_id)
    if not user or user.is_blocked:
        return False
    await check_and_reset_daily_quota(session, user, default_daily)
    return user.daily_quota >= amount


async def consume_download_quota(
    session: AsyncSession,
    telegram_id: int,
    amount: int = 1,
    default_daily: int = 5
) -> bool:
    """
    Attempts to consume `amount` quota unit(s) from user's current daily quota.
    Referral bonus permanently increases daily quota limit upon daily reset.
    Returns True if allowed and deducted, False if quota exhausted.
    """
    user = await get_user_by_id(session, telegram_id)
    if not user or user.is_blocked:
        return False
    
    await check_and_reset_daily_quota(session, user, default_daily)
    
    if user.daily_quota < amount:
        return False
        
    user.daily_quota -= amount
    return True


async def refund_download_quota(session: AsyncSession, telegram_id: int, amount: int = 1) -> bool:
    """
    Refunds quota units if download fails.
    Adds back to daily_quota.
    """
    user = await get_user_by_id(session, telegram_id)
    if not user:
        return False
    user.daily_quota += max(1, amount)
    return True


async def set_user_force_join_exemption(session: AsyncSession, telegram_id: int, is_exempt: bool) -> bool:
    stmt = update(User).where(User.telegram_id == telegram_id).values(is_exempt_from_force_join=is_exempt)
    res = await session.execute(stmt)
    return res.rowcount > 0


async def get_exempt_users(session: AsyncSession, limit: int = 50, offset: int = 0) -> List[User]:
    stmt = select(User).where(User.is_exempt_from_force_join == True).order_by(desc(User.last_active)).limit(limit).offset(offset)
    res = await session.execute(stmt)
    return list(res.scalars().all())


async def set_user_block(session: AsyncSession, telegram_id: int, is_blocked: bool) -> bool:
    stmt = update(User).where(User.telegram_id == telegram_id).values(is_blocked=is_blocked)
    res = await session.execute(stmt)
    return res.rowcount > 0


async def adjust_user_quota(
    session: AsyncSession,
    telegram_id: int,
    daily_diff: int = 0,
    referral_diff: int = 0,
    bonus_diff: int = 0
) -> Optional[User]:
    user = await get_user_by_id(session, telegram_id)
    if not user:
        return None
    if daily_diff:
        user.daily_quota = max(0, (user.daily_quota or 0) + daily_diff)
    if referral_diff:
        user.referral_quota = max(0, (user.referral_quota or 0) + referral_diff)
    if bonus_diff and hasattr(user, 'bonus_quota'):
        user.bonus_quota = max(0, (user.bonus_quota or 0) + bonus_diff)
    await session.flush()
    await session.refresh(user)
    return user


async def search_users(
    session: AsyncSession,
    query: str,
    limit: int = 20,
    offset: int = 0
) -> List[User]:
    stmt = select(User)
    if query.isdigit():
        stmt = stmt.where(or_(
            User.telegram_id == int(query),
            User.username.ilike(f"%{query}%")
        ))
    else:
        stmt = stmt.where(or_(
            User.username.ilike(f"%{query}%"),
            User.first_name.ilike(f"%{query}%"),
            User.last_name.ilike(f"%{query}%")
        ))
    stmt = stmt.order_by(desc(User.last_active)).limit(limit).offset(offset)
    res = await session.execute(stmt)
    return list(res.scalars().all())


async def get_users_paginated(
    session: AsyncSession,
    page: int = 1,
    per_page: int = 6,
    order_by: str = "join_date"
) -> Tuple[List[User], int, int]:
    """
    Returns (users, total_users, total_pages)
    """
    count_stmt = select(func.count(User.id))
    total_users = (await session.execute(count_stmt)).scalar() or 0
    total_pages = max(1, (total_users + per_page - 1) // per_page)
    
    page = max(1, min(page, total_pages))
    offset = (page - 1) * per_page
    
    stmt = select(User)
    if order_by == "last_active":
        stmt = stmt.order_by(desc(User.last_active))
    elif order_by == "downloads":
        stmt = stmt.order_by(desc(User.total_downloads))
    else:
        stmt = stmt.order_by(desc(User.join_date))
        
    stmt = stmt.limit(per_page).offset(offset)
    res = await session.execute(stmt)
    users = list(res.scalars().all())
    return users, total_users, total_pages


async def get_user_overview_stats(session: AsyncSession) -> Dict[str, int]:
    """Returns quick counts for user management dashboard."""
    total = (await session.execute(select(func.count(User.id)))).scalar() or 0
    blocked = (await session.execute(select(func.count(User.id)).where(User.is_blocked == True))).scalar() or 0
    exempt = (await session.execute(select(func.count(User.id)).where(User.is_exempt_from_force_join == True))).scalar() or 0
    today = get_utc_now().date()
    today_start = datetime.datetime.combine(today, datetime.time.min)
    active_today = (await session.execute(select(func.count(User.id)).where(User.last_active >= today_start))).scalar() or 0
    return {
        "total": total,
        "blocked": blocked,
        "exempt": exempt,
        "active_today": active_today
    }


# -------------------------------------------------------------
# Referral Operations & Anti-Cheat
# -------------------------------------------------------------
async def process_referral_award(
    session: AsyncSession,
    invited_id: int,
    referrer_id: int,
    reward_amount: int = 5
) -> bool:
    """
    Validates and executes referral bonus.
    Guarantees:
    - User cannot invite themselves.
    - An invited user can only have one referrer ever.
    - Duplicates are rejected.
    """
    if invited_id == referrer_id:
        return False
        
    # Check if referral already exists
    stmt = select(Referral).where(Referral.invited_id == invited_id)
    existing = (await session.execute(stmt)).scalar_one_or_none()
    if existing:
        return False
        
    referrer = await get_user_by_id(session, referrer_id)
    if not referrer or referrer.is_blocked:
        return False
        
    # Record referral
    ref = Referral(
        referrer_id=referrer_id,
        invited_id=invited_id,
        reward_points=reward_amount,
        created_at=get_utc_now(),
        is_valid=True
    )
    session.add(ref)
    
    # Reward referrer: permanently increases daily quota and adds to today's available quota
    referrer.referral_quota += reward_amount
    referrer.daily_quota += reward_amount
    await session.flush()
    return True


async def get_referral_stats(session: AsyncSession, user_id: int) -> Tuple[int, int]:
    """Returns (successful_referrals_count, total_points_earned)."""
    stmt = select(
        func.count(Referral.id),
        func.coalesce(func.sum(Referral.reward_points), 0)
    ).where(Referral.referrer_id == user_id, Referral.is_valid == True)
    res = await session.execute(stmt)
    count, points = res.first()
    return count, points


# -------------------------------------------------------------
# Download Logging & History
# -------------------------------------------------------------
async def create_download_record(
    session: AsyncSession,
    user_id: int,
    chat_id: int,
    url: str,
    shortcode: Optional[str],
    content_type: str,
    caption: Optional[str] = None
) -> Download:
    dl = Download(
        user_id=user_id,
        chat_id=chat_id,
        url=url,
        shortcode=shortcode,
        content_type=content_type,
        caption=caption,
        status="QUEUED",
        created_at=get_utc_now()
    )
    session.add(dl)
    await session.flush()
    return dl

create_download = create_download_record


async def has_user_downloaded_today(
    session: AsyncSession,
    user_id: int,
    url: str,
    shortcode: Optional[str] = None
) -> bool:
    """
    Checks if this specific user has already completed a download for this media today (UTC/server date).
    Matches either by shortcode or clean URL where status == 'COMPLETED'.
    """
    today_start = get_utc_now().replace(hour=0, minute=0, second=0, microsecond=0)
    clean_url = url.split('?')[0].rstrip('/')

    conditions = [
        Download.user_id == user_id,
        Download.status == "COMPLETED",
        Download.created_at >= today_start
    ]

    if shortcode:
        match_condition = or_(
            Download.shortcode == shortcode,
            Download.url.like(f"%{shortcode}%"),
            Download.url.like(f"%{clean_url}%")
        )
    else:
        match_condition = Download.url.like(f"%{clean_url}%")

    stmt = select(Download.id).where(and_(*conditions, match_condition)).limit(1)
    res = await session.execute(stmt)
    return res.scalar() is not None


async def update_download_status(
    session: AsyncSession,
    download_id: int,
    status: str,
    file_id: Optional[str] = None,
    file_size: int = 0,
    error_message: Optional[str] = None,
    caption: Optional[str] = None
):
    values = {
        "status": status,
        "file_id": file_id,
        "file_size": file_size,
        "error_message": error_message,
        "completed_at": get_utc_now() if status in ("COMPLETED", "FAILED") else None
    }
    if caption is not None:
        values["caption"] = caption

    stmt = update(Download).where(Download.id == download_id).values(**values)
    await session.execute(stmt)
    
    # Update user download counts
    dl_stmt = select(Download.user_id).where(Download.id == download_id)
    user_id = (await session.execute(dl_stmt)).scalar_one_or_none()
    if user_id:
        u_stmt = select(User).where(User.telegram_id == user_id)
        user = (await session.execute(u_stmt)).scalar_one_or_none()
        if user:
            if status == "COMPLETED":
                user.total_downloads += 1
            elif status == "FAILED":
                user.failed_downloads += 1


async def get_download_by_id(session: AsyncSession, download_id: int) -> Optional[Download]:
    stmt = select(Download).where(Download.id == download_id)
    res = await session.execute(stmt)
    return res.scalar_one_or_none()


async def get_user_settings(session: AsyncSession, user_id: int) -> Dict[str, Any]:
    stmt = select(User).where(User.telegram_id == user_id)
    res = await session.execute(stmt)
    user = res.scalar_one_or_none()
    if not user:
        return {
            "send_as_file": False,
            "include_caption": True,
            "default_format": "video"
        }
    return {
        "send_as_file": bool(user.send_as_file),
        "include_caption": bool(user.include_caption),
        "default_format": user.default_format or "video"
    }


async def update_user_settings(
    session: AsyncSession,
    user_id: int,
    send_as_file: Optional[bool] = None,
    include_caption: Optional[bool] = None,
    default_format: Optional[str] = None
) -> Dict[str, Any]:
    stmt = select(User).where(User.telegram_id == user_id)
    res = await session.execute(stmt)
    user = res.scalar_one_or_none()
    if not user:
        return {
            "send_as_file": False,
            "include_caption": True,
            "default_format": "video"
        }
    if send_as_file is not None:
        user.send_as_file = send_as_file
    if include_caption is not None:
        user.include_caption = include_caption
    if default_format is not None:
        user.default_format = default_format
    await session.flush()
    return {
        "send_as_file": bool(user.send_as_file),
        "include_caption": bool(user.include_caption),
        "default_format": user.default_format or "video"
    }


async def get_user_download_history(
    session: AsyncSession,
    user_id: int,
    limit: int = 10,
    offset: int = 0
) -> List[Download]:
    stmt = select(Download).where(
        Download.user_id == user_id
    ).order_by(desc(Download.created_at)).limit(limit).offset(offset)
    res = await session.execute(stmt)
    return list(res.scalars().all())


PLATFORM_CONTENT_TYPES: Dict[str, List[str]] = {
    "instagram": ["reel", "post", "carousel", "story", "highlight", "profile", "tv", "share"],
    "tiktok": ["tiktok"],
    "spotify": ["spotify", "spotify_short", "spotify_collection", "music"],
    "pinterest": ["pinterest"],
    "soundcloud": ["soundcloud", "soundcloud_collection"],
    "reddit": ["reddit"],
}

PLATFORM_META: Dict[str, Tuple[str, str]] = {
    "instagram": ("📸", "اینستاگرام"),
    "tiktok": ("🎵", "تیک‌تاک"),
    "spotify": ("🎧", "اسپاتیفای"),
    "pinterest": ("📌", "پینترست"),
    "soundcloud": ("☁️", "ساندکلود"),
    "reddit": ("👽", "ردیت"),
}


def content_type_to_platform(content_type: str) -> Optional[str]:
    ctype = (content_type or "").lower()
    for plat, types in PLATFORM_CONTENT_TYPES.items():
        if ctype in types:
            return plat
    return None


async def is_platform_enabled(session: AsyncSession, platform_or_ctype: str) -> bool:
    """Checks whether a platform (or content_type belonging to it) is enabled by admin."""
    key = (platform_or_ctype or "").lower()
    plat = key if key in PLATFORM_CONTENT_TYPES else content_type_to_platform(key)
    if not plat:
        return True
    raw = await get_system_setting(session, f"platform_enabled:{plat}", "true")
    return str(raw).strip().lower() not in ("false", "0", "no", "off")


async def set_platform_enabled(session: AsyncSession, platform: str, enabled: bool) -> bool:
    """Enables or disables a specific platform dynamically."""
    plat = (platform or "").lower()
    if plat not in PLATFORM_CONTENT_TYPES:
        return False
    await set_system_setting(
        session,
        key=f"platform_enabled:{plat}",
        value="true" if enabled else "false",
        description=f"Enable/disable {plat} downloads"
    )
    return True


async def get_all_platform_statuses(session: AsyncSession) -> Dict[str, bool]:
    statuses: Dict[str, bool] = {}
    for plat in PLATFORM_CONTENT_TYPES:
        statuses[plat] = await is_platform_enabled(session, plat)
    return statuses


async def get_platform_stats(session: AsyncSession) -> Dict[str, Any]:
    """Returns exact download counts and percentage shares grouped by platform."""
    stmt = select(Download.content_type, func.count(Download.id)).group_by(Download.content_type)
    res = await session.execute(stmt)
    counts_by_plat: Dict[str, int] = {plat: 0 for plat in PLATFORM_CONTENT_TYPES}
    other_count = 0
    total = 0

    for ctype, cnt in res.all():
        total += cnt
        plat = content_type_to_platform(ctype)
        if plat:
            counts_by_plat[plat] += cnt
        else:
            other_count += cnt

    percentages: Dict[str, float] = {}
    for plat in PLATFORM_CONTENT_TYPES:
        percentages[plat] = round((counts_by_plat[plat] / total) * 100, 1) if total > 0 else 0.0

    return {
        "total": total,
        "counts": counts_by_plat,
        "percentages": percentages,
        "other": other_count,
    }


async def get_downloads_categorized(
    session: AsyncSession,
    content_type: Optional[str] = None,
    limit: int = 5,
    offset: int = 0
) -> Tuple[List[Download], int]:
    base_cond = []
    if content_type and content_type != "all":
        if content_type in PLATFORM_CONTENT_TYPES:
            base_cond.append(Download.content_type.in_(PLATFORM_CONTENT_TYPES[content_type]))
        elif content_type == "post":
            base_cond.append(Download.content_type.in_(["post", "carousel", "pinterest", "reddit"]))
        elif content_type == "reel":
            base_cond.append(Download.content_type.in_(["reel", "tiktok"]))
        elif content_type == "audio":
            base_cond.append(Download.content_type.in_(["audio", "spotify", "soundcloud", "music"]))
        else:
            base_cond.append(Download.content_type == content_type)

    count_stmt = select(func.count(Download.id))
    if base_cond:
        count_stmt = count_stmt.where(*base_cond)
    total_count = (await session.execute(count_stmt)).scalar() or 0

    stmt = select(Download)
    if base_cond:
        stmt = stmt.where(*base_cond)
    stmt = stmt.order_by(desc(Download.created_at)).limit(limit).offset(offset)
    res = await session.execute(stmt)
    downloads = list(res.scalars().all())

    return downloads, total_count


async def get_downloads_summary(session: AsyncSession) -> Dict[str, int]:
    stmt = select(Download.content_type, func.count(Download.id)).group_by(Download.content_type)
    res = await session.execute(stmt)
    counts: Dict[str, int] = {}
    total = 0
    for ctype, cnt in res.all():
        counts[ctype] = cnt
        total += cnt

    return {
        "total": total,
        "reel": counts.get("reel", 0) + counts.get("tiktok", 0),
        "post": counts.get("post", 0) + counts.get("carousel", 0) + counts.get("pinterest", 0) + counts.get("reddit", 0),
        "story": counts.get("story", 0),
        "profile": counts.get("profile", 0),
        "audio": counts.get("audio", 0) + counts.get("spotify", 0) + counts.get("soundcloud", 0) + counts.get("music", 0),
    }


async def get_all_downloads_for_export(session: AsyncSession, limit: int = 3000) -> List[Download]:
    stmt = select(Download).order_by(desc(Download.created_at)).limit(limit)
    res = await session.execute(stmt)
    return list(res.scalars().all())


# -------------------------------------------------------------
# Media Cache Operations
# -------------------------------------------------------------
async def get_cached_media(session: AsyncSession, cache_key: str) -> Optional[MediaCache]:
    now = get_utc_now()
    stmt = select(MediaCache).where(
        MediaCache.cache_key == cache_key,
        or_(MediaCache.expires_at == None, MediaCache.expires_at > now)
    )
    res = await session.execute(stmt)
    item = res.scalar_one_or_none()
    if item:
        item.access_count += 1
        await session.flush()
    return item


async def save_media_cache(
    session: AsyncSession,
    cache_key: str,
    content_type: str,
    media_data: List[Dict[str, Any]],
    caption: Optional[str] = None,
    audio_file_id: Optional[str] = None,
    ttl_seconds: int = 259200
) -> MediaCache:
    expires_at = get_utc_now() + datetime.timedelta(seconds=ttl_seconds) if ttl_seconds > 0 else None
    
    # Upsert cache
    stmt = select(MediaCache).where(MediaCache.cache_key == cache_key)
    existing = (await session.execute(stmt)).scalar_one_or_none()
    
    data_str = json.dumps(media_data, ensure_ascii=False)
    if existing:
        existing.content_type = content_type
        existing.media_data_json = data_str
        existing.caption = caption
        if audio_file_id:
            existing.audio_file_id = audio_file_id
        existing.expires_at = expires_at
        existing.access_count += 1
        await session.flush()
        return existing
    
    cache_obj = MediaCache(
        cache_key=cache_key,
        content_type=content_type,
        media_data_json=data_str,
        caption=caption,
        audio_file_id=audio_file_id,
        created_at=get_utc_now(),
        expires_at=expires_at,
        access_count=1
    )
    session.add(cache_obj)
    await session.flush()
    return cache_obj


# -------------------------------------------------------------
# Groups Management
# -------------------------------------------------------------
async def get_or_create_group(session: AsyncSession, group_id: int, title: Optional[str] = None) -> Group:
    stmt = select(Group).where(Group.group_id == group_id)
    res = await session.execute(stmt)
    grp = res.scalar_one_or_none()
    if grp:
        if title and grp.title != title:
            grp.title = title
        return grp
    grp = Group(group_id=group_id, title=title, is_active=True, clean_mode=True, show_buttons=False)
    session.add(grp)
    await session.flush()
    return grp


async def get_group_settings(session: AsyncSession, group_id: int) -> Dict[str, Any]:
    stmt = select(Group).where(Group.group_id == group_id)
    grp = (await session.execute(stmt)).scalar_one_or_none()
    if not grp:
        return {
            "group_id": group_id,
            "title": None,
            "is_active": True,
            "clean_mode": True,
            "show_buttons": False,
            "download_count": 0,
        }
    return {
        "group_id": grp.group_id,
        "title": grp.title,
        "is_active": bool(grp.is_active),
        "clean_mode": bool(grp.clean_mode) if grp.clean_mode is not None else True,
        "show_buttons": bool(grp.show_buttons) if grp.show_buttons is not None else False,
        "download_count": grp.download_count or 0,
    }


async def update_group_settings(
    session: AsyncSession,
    group_id: int,
    title: Optional[str] = None,
    is_active: Optional[bool] = None,
    clean_mode: Optional[bool] = None,
    show_buttons: Optional[bool] = None,
) -> Group:
    grp = await get_or_create_group(session, group_id, title=title)
    if is_active is not None:
        grp.is_active = is_active
    if clean_mode is not None:
        grp.clean_mode = clean_mode
    if show_buttons is not None:
        grp.show_buttons = show_buttons
    await session.flush()
    return grp


async def increment_group_download(session: AsyncSession, group_id: int) -> None:
    stmt = update(Group).where(Group.group_id == group_id).values(
        download_count=func.coalesce(Group.download_count, 0) + 1
    )
    await session.execute(stmt)


async def is_group_active(session: AsyncSession, group_id: int) -> bool:
    stmt = select(Group.is_active).where(Group.group_id == group_id)
    res = await session.execute(stmt)
    val = res.scalar_one_or_none()
    return True if val is None else bool(val)


async def set_group_active(session: AsyncSession, group_id: int, is_active: bool) -> bool:
    stmt = update(Group).where(Group.group_id == group_id).values(is_active=is_active)
    res = await session.execute(stmt)
    return res.rowcount > 0


async def list_groups(session: AsyncSession, limit: int = 50, offset: int = 0) -> List[Group]:
    stmt = select(Group).order_by(desc(Group.download_count)).limit(limit).offset(offset)
    res = await session.execute(stmt)
    return list(res.scalars().all())


# -------------------------------------------------------------
# Mandatory Channels (Force-Join)
# -------------------------------------------------------------
async def get_active_channels(session: AsyncSession) -> List[MandatoryChannel]:
    stmt = select(MandatoryChannel).where(MandatoryChannel.is_active == True)
    res = await session.execute(stmt)
    return list(res.scalars().all())


async def add_mandatory_channel(
    session: AsyncSession,
    channel_id: int,
    title: str,
    invite_link: str,
    username: Optional[str] = None
) -> MandatoryChannel:
    stmt = select(MandatoryChannel).where(MandatoryChannel.channel_id == channel_id)
    existing = (await session.execute(stmt)).scalar_one_or_none()
    if existing:
        existing.title = title
        existing.invite_link = invite_link
        existing.username = username
        existing.is_active = True
        return existing
    
    ch = MandatoryChannel(
        channel_id=channel_id,
        username=username,
        title=title,
        invite_link=invite_link,
        is_active=True
    )
    session.add(ch)
    return ch


async def remove_mandatory_channel(session: AsyncSession, channel_id: int) -> bool:
    stmt = select(MandatoryChannel).where(MandatoryChannel.channel_id == channel_id)
    ch = (await session.execute(stmt)).scalar_one_or_none()
    if ch:
        await session.delete(ch)
        return True
    return False


async def toggle_channel_active(session: AsyncSession, channel_id: int) -> Optional[bool]:
    stmt = select(MandatoryChannel).where(MandatoryChannel.channel_id == channel_id)
    ch = (await session.execute(stmt)).scalar_one_or_none()
    if ch:
        ch.is_active = not ch.is_active
        return ch.is_active
    return None


# -------------------------------------------------------------
# Support Tickets
# -------------------------------------------------------------
async def create_support_ticket(
    session: AsyncSession,
    user_id: int,
    text: str,
    message_id: Optional[int] = None
) -> SupportTicket:
    ticket = SupportTicket(
        user_id=user_id,
        message_id=message_id,
        text=text,
        status="OPEN",
        created_at=get_utc_now()
    )
    session.add(ticket)
    await session.flush()
    return ticket


async def reply_support_ticket(
    session: AsyncSession,
    ticket_id: int,
    admin_id: int,
    reply_text: str
) -> Optional[SupportTicket]:
    stmt = select(SupportTicket).where(SupportTicket.id == ticket_id)
    ticket = (await session.execute(stmt)).scalar_one_or_none()
    if ticket:
        ticket.admin_reply = reply_text
        ticket.replied_by = admin_id
        ticket.status = "ANSWERED"
        ticket.replied_at = get_utc_now()
        await session.flush()
    return ticket


async def get_open_support_tickets(session: AsyncSession, limit: int = 20) -> List[SupportTicket]:
    stmt = select(SupportTicket).where(
        SupportTicket.status == "OPEN"
    ).order_by(desc(SupportTicket.created_at)).limit(limit)
    res = await session.execute(stmt)
    return list(res.scalars().all())


async def get_support_ticket_by_id(session: AsyncSession, ticket_id: int) -> Optional[SupportTicket]:
    stmt = select(SupportTicket).where(SupportTicket.id == ticket_id)
    res = await session.execute(stmt)
    return res.scalar_one_or_none()


# -------------------------------------------------------------
# System Settings & Admin Logs
# -------------------------------------------------------------
async def get_system_setting(session: AsyncSession, key: str, default: Any = None) -> Any:
    stmt = select(SystemSetting.value).where(SystemSetting.key == key)
    val = (await session.execute(stmt)).scalar_one_or_none()
    return val if val is not None else default


async def set_system_setting(session: AsyncSession, key: str, value: Any, description: Optional[str] = None):
    stmt = select(SystemSetting).where(SystemSetting.key == key)
    setting = (await session.execute(stmt)).scalar_one_or_none()
    val_str = str(value)
    if setting:
        setting.value = val_str
        if description:
            setting.description = description
    else:
        setting = SystemSetting(key=key, value=val_str, description=description)
        session.add(setting)
    await session.flush()


async def log_admin_action(session: AsyncSession, admin_id: int, action: str, details: Optional[str] = None):
    log = AdminLog(
        admin_id=admin_id,
        action=action,
        details=details,
        created_at=get_utc_now()
    )
    session.add(log)
    await session.flush()


# -------------------------------------------------------------
# Global Dashboard & Statistics
# -------------------------------------------------------------
async def get_dashboard_stats(session: AsyncSession) -> Dict[str, Any]:
    today = get_utc_now().date()
    today_start = datetime.datetime.combine(today, datetime.time.min)
    
    # Users count
    total_users = (await session.execute(select(func.count(User.id)))).scalar() or 0
    today_users = (await session.execute(
        select(func.count(User.id)).where(User.join_date >= today_start)
    )).scalar() or 0
    active_today = (await session.execute(
        select(func.count(User.id)).where(User.last_active >= today_start)
    )).scalar() or 0
    
    # Downloads count
    total_downloads = (await session.execute(select(func.count(Download.id)))).scalar() or 0
    today_downloads = (await session.execute(
        select(func.count(Download.id)).where(Download.created_at >= today_start)
    )).scalar() or 0
    success_downloads = (await session.execute(
        select(func.count(Download.id)).where(Download.status == "COMPLETED")
    )).scalar() or 0
    failed_downloads = (await session.execute(
        select(func.count(Download.id)).where(Download.status == "FAILED")
    )).scalar() or 0
    
    # Referrals count
    total_referrals = (await session.execute(
        select(func.count(Referral.id)).where(Referral.is_valid == True)
    )).scalar() or 0
    
    # Total processed bytes
    total_bytes = (await session.execute(
        select(func.coalesce(func.sum(Download.file_size), 0)).where(Download.status == "COMPLETED")
    )).scalar() or 0
    
    return {
        "total_users": total_users,
        "today_users": today_users,
        "active_today": active_today,
        "total_downloads": total_downloads,
        "today_downloads": today_downloads,
        "success_downloads": success_downloads,
        "failed_downloads": failed_downloads,
        "total_referrals": total_referrals,
        "total_bytes": total_bytes
    }


# -------------------------------------------------------------
# 500-Channel Exemption Requests
# -------------------------------------------------------------
async def create_exemption_request(
    session: AsyncSession,
    user_id: int,
    reason: str = "500_channels_limit"
) -> Tuple[ExemptionRequest, bool]:
    stmt = select(ExemptionRequest).where(
        ExemptionRequest.user_id == user_id,
        ExemptionRequest.status == "PENDING"
    )
    existing = (await session.execute(stmt)).scalar_one_or_none()
    if existing:
        return existing, False

    req = ExemptionRequest(
        user_id=user_id,
        reason=reason,
        status="PENDING",
        created_at=get_utc_now()
    )
    session.add(req)
    await session.flush()
    return req, True


async def get_pending_exemption_requests(
    session: AsyncSession,
    limit: int = 20
) -> List[ExemptionRequest]:
    stmt = select(ExemptionRequest).where(
        ExemptionRequest.status == "PENDING"
    ).order_by(desc(ExemptionRequest.created_at)).limit(limit)
    res = await session.execute(stmt)
    return list(res.scalars().all())


async def resolve_exemption_request(
    session: AsyncSession,
    request_id: int,
    admin_id: int,
    approve: bool
) -> Optional[ExemptionRequest]:
    stmt = select(ExemptionRequest).where(ExemptionRequest.id == request_id)
    req = (await session.execute(stmt)).scalar_one_or_none()
    if not req:
        return None

    req.status = "APPROVED" if approve else "REJECTED"
    req.reviewed_by = admin_id
    req.reviewed_at = get_utc_now()

    if approve:
        await set_user_force_join_exemption(session, req.user_id, True)

    await session.flush()
    return req


# -------------------------------------------------------------
# Story Profile Daily Views & Limits
# -------------------------------------------------------------
async def get_user_story_view_profiles_today(session: AsyncSession, user_id: int, today_str: str) -> List[str]:
    """Returns list of distinct target usernames for which user viewed stories today."""
    stmt = select(StoryProfileView.target_username).where(
        StoryProfileView.user_id == user_id,
        StoryProfileView.view_date == today_str
    ).distinct()
    res = await session.execute(stmt)
    return [u.lower() for u in res.scalars().all()]


async def record_story_profile_view(session: AsyncSession, user_id: int, target_username: str, today_str: str):
    """Records a story view for a target username on today's date."""
    clean_target = target_username.lower().strip().lstrip('@')
    view = StoryProfileView(
        user_id=user_id,
        target_username=clean_target,
        view_date=today_str,
        created_at=get_utc_now()
    )
    session.add(view)
    await session.flush()


async def check_can_view_story_profile(
    session: AsyncSession,
    user_id: int,
    target_username: str,
    max_allowed: int
) -> Tuple[bool, int, bool]:
    """
    Checks if user can view stories of target_username today.
    Returns:
        (can_view, current_distinct_count, is_already_viewed_today)
    """
    today_str = get_utc_now().strftime("%Y-%m-%d")
    clean_target = target_username.lower().strip().lstrip('@')
    viewed_profiles = await get_user_story_view_profiles_today(session, user_id, today_str)

    if clean_target in viewed_profiles:
        return True, len(viewed_profiles), True

    if len(viewed_profiles) >= max_allowed:
        return False, len(viewed_profiles), False

    return True, len(viewed_profiles), False


# -------------------------------------------------------------
# Story Monitoring Subscriptions
# -------------------------------------------------------------
async def get_user_active_monitors(session: AsyncSession, user_id: int) -> List[StoryMonitor]:
    stmt = select(StoryMonitor).where(
        StoryMonitor.user_id == user_id,
        StoryMonitor.is_active == True
    ).order_by(desc(StoryMonitor.created_at))
    res = await session.execute(stmt)
    return list(res.scalars().all())


async def get_user_monitor(session: AsyncSession, user_id: int, target_username: str) -> Optional[StoryMonitor]:
    clean = target_username.lower().strip().lstrip('@')
    stmt = select(StoryMonitor).where(
        StoryMonitor.user_id == user_id,
        StoryMonitor.target_username == clean,
        StoryMonitor.is_active == True
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def add_story_monitor(
    session: AsyncSession,
    user_id: int,
    target_username: str,
    target_user_id: Optional[str] = None,
    initial_story_ids: Optional[List[str]] = None
) -> StoryMonitor:
    clean = target_username.lower().strip().lstrip('@')
    stmt = select(StoryMonitor).where(
        StoryMonitor.user_id == user_id,
        StoryMonitor.target_username == clean
    )
    existing = (await session.execute(stmt)).scalar_one_or_none()
    initial_json = json.dumps(initial_story_ids or [])
    if existing:
        existing.is_active = True
        if target_user_id:
            existing.target_user_id = target_user_id
        if existing.last_story_ids is None:
            existing.last_story_ids = initial_json
        await session.flush()
        return existing

    mon = StoryMonitor(
        user_id=user_id,
        target_username=clean,
        target_user_id=target_user_id,
        last_story_ids=initial_json,
        is_active=True,
        created_at=get_utc_now()
    )
    session.add(mon)
    await session.flush()
    return mon


async def remove_story_monitor(session: AsyncSession, user_id: int, target_username: str) -> bool:
    clean = target_username.lower().strip().lstrip('@')
    stmt = select(StoryMonitor).where(
        StoryMonitor.user_id == user_id,
        StoryMonitor.target_username == clean,
        StoryMonitor.is_active == True
    )
    mon = (await session.execute(stmt)).scalar_one_or_none()
    if mon:
        mon.is_active = False
        await session.flush()
        return True
    return False


async def get_all_active_monitored_targets(session: AsyncSession) -> Dict[str, List[int]]:
    """Returns mapping: target_username -> list of user_ids monitoring it."""
    stmt = select(StoryMonitor.target_username, StoryMonitor.user_id).where(
        StoryMonitor.is_active == True
    )
    res = await session.execute(stmt)
    mapping: Dict[str, List[int]] = {}
    for target, uid in res.all():
        t = target.lower()
        if t not in mapping:
            mapping[t] = []
        mapping[t].append(uid)
    return mapping


async def update_monitor_stories(
    session: AsyncSession,
    target_username: str,
    story_ids: List[str]
):
    """Updates last_story_ids and timestamps for all monitors of target_username."""
    clean = target_username.lower().strip().lstrip('@')
    stmt = select(StoryMonitor).where(
        StoryMonitor.target_username == clean,
        StoryMonitor.is_active == True
    )
    res = await session.execute(stmt)
    monitors = res.scalars().all()
    now = get_utc_now()
    ids_json = json.dumps(story_ids)
    for m in monitors:
        m.last_story_ids = ids_json
        m.last_story_count = len(story_ids)
        m.last_checked_at = now
        m.last_notified_at = now
    await session.flush()


async def get_story_monitoring_stats(session: AsyncSession) -> Dict[str, Any]:
    stmt_total = select(func.count(StoryMonitor.id)).where(StoryMonitor.is_active == True)
    total_monitors = (await session.execute(stmt_total)).scalar() or 0

    stmt_distinct = select(func.count(func.distinct(StoryMonitor.target_username))).where(StoryMonitor.is_active == True)
    distinct_targets = (await session.execute(stmt_distinct)).scalar() or 0

    stmt_users = select(func.count(func.distinct(StoryMonitor.user_id))).where(StoryMonitor.is_active == True)
    distinct_users = (await session.execute(stmt_users)).scalar() or 0

    return {
        "total_monitors": total_monitors,
        "distinct_targets": distinct_targets,
        "distinct_users": distinct_users
    }


# -------------------------------------------------------------
# Dynamic Story & Monitoring Settings Helper
# -------------------------------------------------------------
async def get_dynamic_story_settings(session: AsyncSession) -> Dict[str, int]:
    from bot.config import settings
    story_quota_cost = await get_system_setting(session, "story_quota_cost", settings.STORY_QUOTA_COST)
    max_story_profiles = await get_system_setting(session, "max_story_profiles_per_day", settings.MAX_STORY_PROFILES_PER_DAY)
    story_monitor_quota_cost = await get_system_setting(session, "story_monitor_quota_cost", settings.STORY_MONITOR_QUOTA_COST)
    max_monitored_profiles = await get_system_setting(session, "max_monitored_profiles_per_user", settings.MAX_MONITORED_PROFILES_PER_USER)

    return {
        "story_quota_cost": int(story_quota_cost),
        "max_story_profiles_per_day": int(max_story_profiles),
        "story_monitor_quota_cost": int(story_monitor_quota_cost),
        "max_monitored_profiles_per_user": int(max_monitored_profiles)
    }


# -------------------------------------------------------------
# Daily Midnight Summary Stats
# -------------------------------------------------------------
async def get_daily_summary_stats(
    session: AsyncSession,
    target_date: Optional[datetime.date] = None
) -> Dict[str, Any]:
    now = get_utc_now()
    if target_date is None:
        today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        today_end = now
        date_str = now.strftime("%Y-%m-%d")
    else:
        today_start = datetime.datetime.combine(target_date, datetime.time.min)
        today_end = datetime.datetime.combine(target_date, datetime.time.max)
        date_str = target_date.strftime("%Y-%m-%d")

    # 1. New members joined in this period
    stmt_new = select(func.count(User.id)).where(
        User.join_date >= today_start,
        User.join_date <= today_end
    )
    new_users = (await session.execute(stmt_new)).scalar() or 0

    # 2. Active users in this period
    stmt_active = select(func.count(User.id)).where(
        User.last_active >= today_start,
        User.last_active <= today_end
    )
    active_users = (await session.execute(stmt_active)).scalar() or 0

    # 3. Total downloads initiated in this period
    stmt_dl_total = select(func.count(Download.id)).where(
        Download.created_at >= today_start,
        Download.created_at <= today_end
    )
    total_downloads = (await session.execute(stmt_dl_total)).scalar() or 0

    # 4. Successful vs Failed
    stmt_dl_success = select(func.count(Download.id)).where(
        Download.created_at >= today_start,
        Download.created_at <= today_end,
        Download.status == "COMPLETED"
    )
    success_downloads = (await session.execute(stmt_dl_success)).scalar() or 0

    stmt_dl_failed = select(func.count(Download.id)).where(
        Download.created_at >= today_start,
        Download.created_at <= today_end,
        Download.status == "FAILED"
    )
    failed_downloads = (await session.execute(stmt_dl_failed)).scalar() or 0

    # 5. Breakdown by content_type
    stmt_breakdown = select(
        Download.content_type,
        func.count(Download.id)
    ).where(
        Download.created_at >= today_start,
        Download.created_at <= today_end
    ).group_by(Download.content_type)
    
    breakdown_rows = (await session.execute(stmt_breakdown)).all()
    content_counts = {row[0]: row[1] for row in breakdown_rows}

    # Identify most downloaded content type
    top_content_type = "نامشخص"
    top_content_count = 0
    if content_counts:
        top_tuple = max(content_counts.items(), key=lambda x: x[1])
        top_content_type = top_tuple[0]
        top_content_count = top_tuple[1]

    # Map content types to Persian labels
    persian_labels = {
        "reel": "🎬 ریلز (Reels)",
        "post": "🖼 پست و عکس",
        "carousel": "📑 پست چندتایی (آلبوم)",
        "story": "📸 استوری (Story)",
        "highlight": "🌟 هایلایت (Highlight)",
        "profile": "👤 عکس پروفایل",
        "audio": "🎵 صدای ویدیو (MP3)",
        "spotify": "🎧 آهنگ اسپاتیفای",
        "music": "🎵 موزیک (جستجوی اینلاین)",
        "tiktok": "🎵 ویدیو تیک‌تاک",
        "pinterest": "📌 محتوای پینترست",
        "soundcloud": "☁️ آهنگ ساندکلود",
        "reddit": "👽 پست ردیت"
    }
    top_persian = persian_labels.get(top_content_type, top_content_type)

    # 6. Total bytes processed in this period
    stmt_bytes = select(
        func.coalesce(func.sum(Download.file_size), 0)
    ).where(
        Download.created_at >= today_start,
        Download.created_at <= today_end,
        Download.status == "COMPLETED"
    )
    total_bytes = (await session.execute(stmt_bytes)).scalar() or 0

    return {
        "date_str": date_str,
        "new_users": new_users,
        "active_users": active_users,
        "total_downloads": total_downloads,
        "success_downloads": success_downloads,
        "failed_downloads": failed_downloads,
        "content_counts": content_counts,
        "persian_labels": persian_labels,
        "top_content_type": top_content_type,
        "top_persian": top_persian,
        "top_content_count": top_content_count,
        "total_bytes": total_bytes
    }


# -------------------------------------------------------------
# Targeted Broadcast Helpers
# -------------------------------------------------------------
async def get_targeted_broadcast_users(
    session: AsyncSession,
    audience_type: str
) -> List[int]:
    now = get_utc_now()
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    three_days_ago = now - datetime.timedelta(days=3)

    if audience_type == "active_today":
        stmt = select(User.telegram_id).where(
            User.is_blocked == False,
            User.last_active >= today_start
        )
    elif audience_type == "exhausted_quota":
        stmt = select(User.telegram_id).where(
            User.is_blocked == False,
            User.daily_quota <= 0,
            User.bonus_quota <= 0
        )
    elif audience_type == "inactive_3days":
        stmt = select(User.telegram_id).where(
            User.is_blocked == False,
            User.last_active < three_days_ago
        )
    else:  # "all"
        stmt = select(User.telegram_id).where(User.is_blocked == False)

    return list((await session.execute(stmt)).scalars().all())


async def get_broadcast_audiences_count(session: AsyncSession) -> Dict[str, int]:
    now = get_utc_now()
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    three_days_ago = now - datetime.timedelta(days=3)

    all_count = (await session.execute(
        select(func.count(User.id)).where(User.is_blocked == False)
    )).scalar() or 0

    active_today = (await session.execute(
        select(func.count(User.id)).where(User.is_blocked == False, User.last_active >= today_start)
    )).scalar() or 0

    exhausted_quota = (await session.execute(
        select(func.count(User.id)).where(User.is_blocked == False, User.daily_quota <= 0, User.bonus_quota <= 0)
    )).scalar() or 0

    inactive_3days = (await session.execute(
        select(func.count(User.id)).where(User.is_blocked == False, User.last_active < three_days_ago)
    )).scalar() or 0

    return {
        "all": all_count,
        "active_today": active_today,
        "exhausted_quota": exhausted_quota,
        "inactive_3days": inactive_3days
    }


# -------------------------------------------------------------
# Dual Archive Channel Helpers (Permanent Primary + Backup)
# -------------------------------------------------------------
async def get_archived_media(session: AsyncSession, cache_key: str) -> Optional[ArchivedMedia]:
    stmt = select(ArchivedMedia).where(ArchivedMedia.cache_key == cache_key)
    return (await session.execute(stmt)).scalar_one_or_none()


async def save_archived_media(
    session: AsyncSession,
    cache_key: str,
    content_type: str,
    media_data: List[Dict[str, Any]],
    caption: Optional[str] = None,
    audio_file_id: Optional[str] = None,
    primary_channel_id: Optional[int] = None,
    primary_message_ids: Optional[List[int]] = None,
    backup_channel_id: Optional[int] = None,
    backup_message_ids: Optional[List[int]] = None,
    total_size: int = 0,
) -> ArchivedMedia:
    plat = content_type_to_platform(content_type)
    existing = await get_archived_media(session, cache_key)
    if existing:
        existing.content_type = content_type
        existing.platform = plat
        existing.media_data_json = json.dumps(media_data, ensure_ascii=False)
        if caption is not None:
            existing.caption = caption
        if audio_file_id is not None:
            existing.audio_file_id = audio_file_id
        if primary_channel_id is not None:
            existing.primary_channel_id = primary_channel_id
        if primary_message_ids is not None:
            existing.primary_message_ids_json = json.dumps(primary_message_ids)
        if backup_channel_id is not None:
            existing.backup_channel_id = backup_channel_id
        if backup_message_ids is not None:
            existing.backup_message_ids_json = json.dumps(backup_message_ids)
        if total_size > 0:
            existing.total_size = total_size
        await session.flush()
        return existing

    rec = ArchivedMedia(
        cache_key=cache_key,
        content_type=content_type,
        platform=plat,
        primary_channel_id=primary_channel_id,
        primary_message_ids_json=json.dumps(primary_message_ids) if primary_message_ids else None,
        backup_channel_id=backup_channel_id,
        backup_message_ids_json=json.dumps(backup_message_ids) if backup_message_ids else None,
        media_data_json=json.dumps(media_data, ensure_ascii=False),
        caption=caption,
        audio_file_id=audio_file_id,
        total_size=total_size,
    )
    session.add(rec)
    await session.flush()
    return rec


async def get_archive_stats(session: AsyncSession) -> Dict[str, Any]:
    count = (await session.execute(select(func.count(ArchivedMedia.id)))).scalar() or 0
    total_bytes = (await session.execute(
        select(func.coalesce(func.sum(ArchivedMedia.total_size), 0))
    )).scalar() or 0
    return {"count": count, "total_bytes": total_bytes}


# -------------------------------------------------------------
# Admin Story Monitor & Unified Activity Feed Queries
# -------------------------------------------------------------
async def get_story_monitors_admin(
    session: AsyncSession,
    active_only: bool = True,
    query: Optional[str] = None,
    limit: int = 8,
    offset: int = 0,
) -> Tuple[List[Tuple[StoryMonitor, Optional[User]]], int]:
    """Lists story monitor subscriptions joined with User info, with optional filter & search."""
    base_stmt = select(StoryMonitor, User).outerjoin(User, StoryMonitor.user_id == User.telegram_id)
    count_stmt = select(func.count(StoryMonitor.id)).outerjoin(User, StoryMonitor.user_id == User.telegram_id)

    conditions = []
    if active_only:
        conditions.append(StoryMonitor.is_active == True)

    if query:
        q = query.strip().lstrip("@").lower()
        if q.isdigit():
            conditions.append(or_(
                StoryMonitor.user_id == int(q),
                func.lower(StoryMonitor.target_username).contains(q),
            ))
        else:
            conditions.append(or_(
                func.lower(StoryMonitor.target_username).contains(q),
                func.lower(func.coalesce(User.username, "")).contains(q),
                func.lower(func.coalesce(User.first_name, "")).contains(q),
            ))

    if conditions:
        base_stmt = base_stmt.where(and_(*conditions))
        count_stmt = count_stmt.where(and_(*conditions))

    total = (await session.execute(count_stmt)).scalar() or 0
    stmt = (
        base_stmt
        .order_by(desc(StoryMonitor.is_active), desc(StoryMonitor.created_at))
        .limit(limit)
        .offset(offset)
    )
    rows = list((await session.execute(stmt)).all())
    return rows, total


async def get_story_monitors_grouped_by_page(
    session: AsyncSession,
    limit: int = 6,
    offset: int = 0,
) -> Tuple[List[Dict[str, Any]], int]:
    """Groups active StoryMonitor rows by Instagram target page with all subscribing users."""
    stmt = (
        select(StoryMonitor, User)
        .outerjoin(User, StoryMonitor.user_id == User.telegram_id)
        .where(StoryMonitor.is_active == True)
        .order_by(StoryMonitor.target_username, desc(StoryMonitor.created_at))
    )
    rows = list((await session.execute(stmt)).all())
    grouped: Dict[str, Dict[str, Any]] = {}
    for mon, user in rows:
        t = mon.target_username.lower()
        if t not in grouped:
            grouped[t] = {
                "target_username": t,
                "count": 0,
                "last_checked_at": mon.last_checked_at,
                "last_notified_at": mon.last_notified_at,
                "last_story_count": mon.last_story_count or 0,
                "users": [],
            }
        entry = grouped[t]
        entry["count"] += 1
        if mon.last_checked_at and (not entry["last_checked_at"] or mon.last_checked_at > entry["last_checked_at"]):
            entry["last_checked_at"] = mon.last_checked_at
        if mon.last_notified_at and (not entry["last_notified_at"] or mon.last_notified_at > entry["last_notified_at"]):
            entry["last_notified_at"] = mon.last_notified_at
        entry["last_story_count"] = max(entry["last_story_count"], mon.last_story_count or 0)
        entry["users"].append({
            "monitor_id": mon.id,
            "user_id": mon.user_id,
            "username": user.username if user else None,
            "first_name": user.first_name if user else None,
            "created_at": mon.created_at,
        })

    ordered = sorted(grouped.values(), key=lambda x: (-x["count"], x["target_username"]))
    total_pages = len(ordered)
    return ordered[offset:offset + limit], total_pages


async def get_all_story_monitors_for_export(
    session: AsyncSession,
    limit: int = 5000,
) -> List[Tuple[StoryMonitor, Optional[User]]]:
    stmt = (
        select(StoryMonitor, User)
        .outerjoin(User, StoryMonitor.user_id == User.telegram_id)
        .order_by(desc(StoryMonitor.is_active), desc(StoryMonitor.created_at))
        .limit(limit)
    )
    return list((await session.execute(stmt)).all())


async def admin_remove_story_monitor_by_id(
    session: AsyncSession,
    monitor_id: int,
) -> Optional[Tuple[str, int]]:
    stmt = select(StoryMonitor).where(StoryMonitor.id == monitor_id)
    mon = (await session.execute(stmt)).scalar_one_or_none()
    if not mon:
        return None
    mon.is_active = False
    await session.flush()
    return mon.target_username, mon.user_id


async def get_activity_summary_counts(session: AsyncSession) -> Dict[str, int]:
    """Returns exact counts across every activity table for the admin Activity Hub."""
    downloads = (await session.execute(select(func.count(Download.id)))).scalar() or 0
    monitors_active = (await session.execute(
        select(func.count(StoryMonitor.id)).where(StoryMonitor.is_active == True)
    )).scalar() or 0
    monitors_total = (await session.execute(select(func.count(StoryMonitor.id)))).scalar() or 0
    story_views = (await session.execute(select(func.count(StoryProfileView.id)))).scalar() or 0
    referrals = (await session.execute(select(func.count(Referral.id)))).scalar() or 0
    users = (await session.execute(select(func.count(User.id)))).scalar() or 0
    tickets_total = (await session.execute(select(func.count(SupportTicket.id)))).scalar() or 0
    tickets_open = (await session.execute(
        select(func.count(SupportTicket.id)).where(SupportTicket.status == "OPEN")
    )).scalar() or 0
    exemptions_pending = (await session.execute(
        select(func.count(ExemptionRequest.id)).where(ExemptionRequest.status == "PENDING")
    )).scalar() or 0
    admin_logs = (await session.execute(select(func.count(AdminLog.id)))).scalar() or 0
    return {
        "downloads": downloads,
        "monitors_active": monitors_active,
        "monitors_total": monitors_total,
        "story_views": story_views,
        "referrals": referrals,
        "users": users,
        "tickets_total": tickets_total,
        "tickets_open": tickets_open,
        "exemptions_pending": exemptions_pending,
        "admin_logs": admin_logs,
    }


async def get_unified_activity_feed(
    session: AsyncSession,
    category: str = "all",
    limit: int = 8,
    offset: int = 0,
) -> Tuple[List[Dict[str, Any]], int]:
    """
    Returns an accurately ordered chronological feed of ALL bot activities across tables:
    categories: 'all' | 'downloads' | 'monitors' | 'story_views' | 'users' | 'tickets' | 'admin_logs'
    """
    fetch_n = min(max(offset + limit + 10, 40), 250)
    events: List[Dict[str, Any]] = []

    def _u_info(user: Optional[User], uid: int) -> Dict[str, Any]:
        return {
            "user_id": uid,
            "username": user.username if user else None,
            "first_name": user.first_name if user else None,
        }

    # Pre-fetch user map for referrals/admin logs when needed
    async def _user_map(ids: List[int]) -> Dict[int, User]:
        clean_ids = list({i for i in ids if i})
        if not clean_ids:
            return {}
        res = await session.execute(select(User).where(User.telegram_id.in_(clean_ids)))
        return {u.telegram_id: u for u in res.scalars().all()}

    if category in ("all", "downloads"):
        q_limit = limit if category == "downloads" else fetch_n
        q_offset = offset if category == "downloads" else 0
        rows = (await session.execute(
            select(Download, User)
            .outerjoin(User, Download.user_id == User.telegram_id)
            .order_by(desc(Download.created_at))
            .limit(q_limit)
            .offset(q_offset)
        )).all()
        for dl, u in rows:
            events.append({
                "kind": "download",
                "id": dl.id,
                "ts": dl.created_at or get_utc_now(),
                "user": _u_info(u, dl.user_id),
                "content_type": dl.content_type,
                "platform": content_type_to_platform(dl.content_type) or dl.content_type,
                "status": dl.status,
                "url": dl.url,
                "file_size": dl.file_size or 0,
                "error": (dl.error_message or "")[:80],
            })
        if category == "downloads":
            total = (await session.execute(select(func.count(Download.id)))).scalar() or 0
            return events, total

    if category in ("all", "monitors"):
        q_limit = limit if category == "monitors" else fetch_n
        q_offset = offset if category == "monitors" else 0
        rows = (await session.execute(
            select(StoryMonitor, User)
            .outerjoin(User, StoryMonitor.user_id == User.telegram_id)
            .order_by(desc(StoryMonitor.created_at))
            .limit(q_limit)
            .offset(q_offset)
        )).all()
        for mon, u in rows:
            events.append({
                "kind": "monitor",
                "id": mon.id,
                "ts": mon.created_at or get_utc_now(),
                "user": _u_info(u, mon.user_id),
                "target": mon.target_username,
                "is_active": bool(mon.is_active),
                "story_count": mon.last_story_count or 0,
                "last_checked": mon.last_checked_at,
            })
        if category == "monitors":
            total = (await session.execute(select(func.count(StoryMonitor.id)))).scalar() or 0
            return events, total

    if category in ("all", "story_views"):
        q_limit = limit if category == "story_views" else fetch_n
        q_offset = offset if category == "story_views" else 0
        rows = (await session.execute(
            select(StoryProfileView, User)
            .outerjoin(User, StoryProfileView.user_id == User.telegram_id)
            .order_by(desc(StoryProfileView.created_at))
            .limit(q_limit)
            .offset(q_offset)
        )).all()
        for sv, u in rows:
            events.append({
                "kind": "story_view",
                "id": sv.id,
                "ts": sv.created_at or get_utc_now(),
                "user": _u_info(u, sv.user_id),
                "target": sv.target_username,
                "view_date": sv.view_date,
            })
        if category == "story_views":
            total = (await session.execute(select(func.count(StoryProfileView.id)))).scalar() or 0
            return events, total

    if category in ("all", "users"):
        u_rows = list((await session.execute(
            select(User).order_by(desc(User.join_date)).limit(fetch_n)
        )).scalars().all())
        for u in u_rows:
            events.append({
                "kind": "user_join",
                "id": u.id,
                "ts": u.join_date or get_utc_now(),
                "user": _u_info(u, u.telegram_id),
                "referrer_id": u.referrer_id,
            })
        r_rows = list((await session.execute(
            select(Referral).order_by(desc(Referral.created_at)).limit(fetch_n)
        )).scalars().all())
        ref_ids = []
        for r in r_rows:
            ref_ids.extend([r.referrer_id, r.invited_id])
        umap = await _user_map(ref_ids)
        for r in r_rows:
            events.append({
                "kind": "referral",
                "id": r.id,
                "ts": r.created_at or get_utc_now(),
                "user": _u_info(umap.get(r.referrer_id), r.referrer_id),
                "invited": _u_info(umap.get(r.invited_id), r.invited_id),
                "reward": r.reward_points,
            })
        if category == "users":
            events.sort(key=lambda e: e["ts"], reverse=True)
            total = len(events)
            return events[offset:offset + limit], total

    if category in ("all", "tickets"):
        t_rows = (await session.execute(
            select(SupportTicket, User)
            .outerjoin(User, SupportTicket.user_id == User.telegram_id)
            .order_by(desc(SupportTicket.created_at))
            .limit(fetch_n)
        )).all()
        for t, u in t_rows:
            events.append({
                "kind": "ticket",
                "id": t.id,
                "ts": t.created_at or get_utc_now(),
                "user": _u_info(u, t.user_id),
                "status": t.status,
                "text": (t.text or "")[:65],
            })
        e_rows = (await session.execute(
            select(ExemptionRequest, User)
            .outerjoin(User, ExemptionRequest.user_id == User.telegram_id)
            .order_by(desc(ExemptionRequest.created_at))
            .limit(fetch_n)
        )).all()
        for ex, u in e_rows:
            events.append({
                "kind": "exemption",
                "id": ex.id,
                "ts": ex.created_at or get_utc_now(),
                "user": _u_info(u, ex.user_id),
                "status": ex.status,
                "reason": ex.reason,
            })
        if category == "tickets":
            events.sort(key=lambda e: e["ts"], reverse=True)
            total = len(events)
            return events[offset:offset + limit], total

    if category in ("all", "admin_logs"):
        q_limit = limit if category == "admin_logs" else fetch_n
        q_offset = offset if category == "admin_logs" else 0
        a_rows = list((await session.execute(
            select(AdminLog).order_by(desc(AdminLog.created_at)).limit(q_limit).offset(q_offset)
        )).scalars().all())
        umap = await _user_map([a.admin_id for a in a_rows])
        for a in a_rows:
            events.append({
                "kind": "admin_log",
                "id": a.id,
                "ts": a.created_at or get_utc_now(),
                "user": _u_info(umap.get(a.admin_id), a.admin_id),
                "action": a.action,
                "details": (a.details or "")[:80],
            })
        if category == "admin_logs":
            total = (await session.execute(select(func.count(AdminLog.id)))).scalar() or 0
            return events, total

    events.sort(key=lambda e: e["ts"], reverse=True)
    return events[offset:offset + limit], len(events)

