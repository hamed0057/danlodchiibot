import asyncio
import os
import sys
import unittest
from pathlib import Path

# Add project root to path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# Ensure tests run on an isolated test database
test_db_path = Path(__file__).resolve().parent.parent / "data" / "test_bot.db"
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{test_db_path}"

from bot.config import settings
settings.DATABASE_URL = f"sqlite+aiosqlite:///{test_db_path}"

import bot.database.session as db_session
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
db_session.engine = create_async_engine(settings.DATABASE_URL, echo=False, future=True)
db_session.async_session_maker = async_sessionmaker(
    bind=db_session.engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autocommit=False,
    autoflush=False
)

from bot.database.session import init_db, get_db_session
from bot.database import crud
from bot.downloader.extractor import extract_instagram_url, parse_instagram_url
from bot.downloader.audio import extract_audio_from_video
from bot.queue.job import DownloadJob, JobStatus
import imageio_ffmpeg
import psutil

class BotIntegrationTestSuite(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await init_db()

    async def test_01_url_extractor_and_parser(self):
        """Test URL parsing and content type detection."""
        # 1. Reel
        reel_url = "https://www.instagram.com/reel/C45abc123/?igsh=MzRlODBiNWFlZA=="
        clean = extract_instagram_url(f"Check out this cool video: {reel_url}")
        self.assertIsNotNone(clean)
        ctype, code = parse_instagram_url(clean)
        self.assertEqual(ctype, "reel")
        self.assertEqual(code, "C45abc123")

        # 2. Post
        post_url = "https://instagram.com/p/Cz9876543/"
        ctype, code = parse_instagram_url(post_url)
        self.assertEqual(ctype, "post")
        self.assertEqual(code, "Cz9876543")

        # 3. Profile
        profile_url = "https://www.instagram.com/cristiano"
        ctype, code = parse_instagram_url(profile_url)
        self.assertEqual(ctype, "profile")
        self.assertEqual(code, "cristiano")

        # 4. Story
        story_url = "https://www.instagram.com/stories/some_user/33123456789/"
        ctype, code = parse_instagram_url(story_url)
        self.assertEqual(ctype, "story")
        self.assertEqual(code, "some_user_33123456789")

    async def test_02_user_and_quota_consumption(self):
        """Test user registration, permanent daily quota from referrals, and daily reset renewal."""
        import random
        test_uid = random.randint(10000000, 99999999)
        async with get_db_session() as session:
            user, is_new = await crud.get_or_create_user(
                session=session,
                telegram_id=test_uid,
                username=f"testuser_{test_uid}",
                first_name="Test",
                default_daily_quota=2
            )
            self.assertEqual(user.daily_quota, 2)
            self.assertEqual(user.referral_quota, 0)
            self.assertEqual(crud.get_user_max_daily_quota(user, default_daily_quota=2), 2)

            # Consume 1st quota
            has_q = await crud.consume_download_quota(session, test_uid, default_daily=2)
            self.assertTrue(has_q)
            self.assertEqual(user.daily_quota, 1)

            # Consume 2nd quota
            has_q = await crud.consume_download_quota(session, test_uid, default_daily=2)
            self.assertTrue(has_q)
            self.assertEqual(user.daily_quota, 0)

            # Consume 3rd quota (should fail because daily_quota is 0)
            has_q = await crud.consume_download_quota(session, test_uid, default_daily=2)
            self.assertFalse(has_q)

            # Now award user 10 referrals (each +10 daily quota -> +100 permanent daily quota!)
            for i in range(10):
                dummy_inv_id = random.randint(100000000, 999999999)
                await crud.process_referral_award(session, invited_id=dummy_inv_id, referrer_id=test_uid, reward_amount=10)

            # Verify referral_quota is now 100
            self.assertEqual(user.referral_quota, 100)
            # Max daily quota is now base (2) + referrals (100) = 102!
            self.assertEqual(crud.get_user_max_daily_quota(user, default_daily_quota=2), 102)

            # Simulate next day daily reset
            user.daily_reset_date = "2020-01-01"
            has_reset = await crud.check_and_reset_daily_quota(session, user, default_daily_quota=2)
            self.assertTrue(has_reset)
            # Quota renewed to full 102 daily limit!
            self.assertEqual(user.daily_quota, 102)
            # Referral bonus is NOT consumed or wiped
            self.assertEqual(user.referral_quota, 100)

    async def test_03_referral_anti_cheat(self):
        """Test anti-cheat referral validation."""
        import random
        ref_id = random.randint(10000000, 49999999)
        invited_id = random.randint(50000000, 99999999)

        async with get_db_session() as session:
            # Register referrer
            await crud.get_or_create_user(session, telegram_id=ref_id, username=f"ref_{ref_id}")
            
            # 1. Self-referral attempt
            awarded = await crud.process_referral_award(session, invited_id=ref_id, referrer_id=ref_id)
            self.assertFalse(awarded)

            # 2. Legitimate referral
            awarded = await crud.process_referral_award(session, invited_id=invited_id, referrer_id=ref_id, reward_amount=5)
            self.assertTrue(awarded)

            # Check referrer balance
            referrer = await crud.get_user_by_id(session, ref_id)
            self.assertEqual(referrer.referral_quota, 5)

            # 3. Duplicate referral attempt for same invited user
            awarded_again = await crud.process_referral_award(session, invited_id=invited_id, referrer_id=ref_id)
            self.assertFalse(awarded_again)

    async def test_04_cache_engine(self):
        """Test media caching and retrieval."""
        import random
        test_key = f"test_cache_shortcode_{random.randint(10000, 99999)}"
        dummy_media = [
            {"type": "video", "file_id": "BAACAgIAAxkBAAIXdummy", "file_name": "vid.mp4", "file_size": 1024000}
        ]

        async with get_db_session() as session:
            await crud.save_media_cache(
                session=session,
                cache_key=test_key,
                content_type="reel",
                media_data=dummy_media,
                caption="Cool Reel",
                ttl_seconds=3600
            )

            # Retrieve from cache
            cached = await crud.get_cached_media(session, test_key)
            self.assertIsNotNone(cached)
            self.assertEqual(cached.content_type, "reel")
            self.assertEqual(cached.caption, "Cool Reel")
            self.assertEqual(cached.access_count, 2)  # initial + get

    async def test_05_ffmpeg_binary(self):
        """Verify ffmpeg executable from imageio-ffmpeg is operational."""
        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
        self.assertTrue(os.path.exists(ffmpeg_exe))
        
        proc = await asyncio.create_subprocess_exec(
            ffmpeg_exe, "-version",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE
        )
        stdout, _ = await proc.communicate()
        self.assertEqual(proc.returncode, 0)
        self.assertIn(b"ffmpeg version", stdout)

    async def test_06_dashboard_and_monitoring(self):
        """Test system dashboard statistics & hardware metrics."""
        async with get_db_session() as session:
            stats = await crud.get_dashboard_stats(session)
            self.assertIn("total_users", stats)
            self.assertIn("total_downloads", stats)
            self.assertIn("total_referrals", stats)

        cpu = psutil.cpu_percent(interval=0.05)
        self.assertGreaterEqual(cpu, 0.0)
        ram = psutil.virtual_memory()
        self.assertGreater(ram.total, 0)

    async def test_07_quota_multi_amount_and_refund(self):
        """Test story quota consumption (amount=2) and refund on download failure."""
        import random
        test_uid = random.randint(10000000, 99999999)
        async with get_db_session() as session:
            user, _ = await crud.get_or_create_user(
                session=session,
                telegram_id=test_uid,
                username=f"quota_user_{test_uid}",
                default_daily_quota=5
            )
            self.assertEqual(user.daily_quota, 5)

            # 1. Consume 2 quota points (Story viewing cost)
            has_q = await crud.consume_download_quota(session, test_uid, amount=2, default_daily=5)
            self.assertTrue(has_q)
            self.assertEqual(user.daily_quota, 3)

            # 2. Simulate download failure -> Refund 2 quota points
            refunded = await crud.refund_download_quota(session, test_uid, amount=2)
            self.assertTrue(refunded)
            self.assertEqual(user.daily_quota, 5)

            # 3. Test insufficient quota for story
            await crud.consume_download_quota(session, test_uid, amount=4, default_daily=5)
            self.assertEqual(user.daily_quota, 1)
            # Only 1 left, story requires 2 -> should fail!
            has_q_story = await crud.consume_download_quota(session, test_uid, amount=2, default_daily=5)
            self.assertFalse(has_q_story)
            # Quota should remain 1, not deducted
            self.assertEqual(user.daily_quota, 1)

    async def test_08_force_join_500_exemption(self):
        """Test 500-channel force-join exemption request lifecycle."""
        import random
        test_uid = random.randint(10000000, 99999999)
        async with get_db_session() as session:
            user, _ = await crud.get_or_create_user(session, telegram_id=test_uid, username=f"ex_{test_uid}")
            self.assertFalse(user.is_exempt_from_force_join)

            # 1. User submits exemption request
            req, is_new = await crud.create_exemption_request(session, test_uid, reason="500_channels_limit")
            self.assertTrue(is_new)
            self.assertEqual(req.status, "PENDING")

            # 2. Duplicate submission returns existing request
            req2, is_new2 = await crud.create_exemption_request(session, test_uid)
            self.assertFalse(is_new2)
            self.assertEqual(req.id, req2.id)

            # 3. Admin approves request
            resolved = await crud.resolve_exemption_request(session, req.id, admin_id=10000001, approve=True)
            self.assertIsNotNone(resolved)
            self.assertEqual(resolved.status, "APPROVED")

            # 4. Verify user is now exempt
            user_after = await crud.get_user_by_id(session, test_uid)
            self.assertTrue(user_after.is_exempt_from_force_join)

            # 5. Verify user appears in exempt users list
            exempt_list = await crud.get_exempt_users(session)
            self.assertTrue(any(u.telegram_id == test_uid for u in exempt_list))

    async def test_09_account_pool_anti_ban_and_rotation(self):
        """Test multi-account cookie pool, cooldowns, and anti-ban jitter settings."""
        from bot.downloader.account_pool import AccountPoolManager, AccountSession
        import tempfile

        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            cookie1 = temp_path / "cookies_acc1.txt"
            cookie1.write_text(
                "# Netscape HTTP Cookie File\n"
                ".instagram.com\tTRUE\t/\tTRUE\t2000000000\tsessionid\tsess_test_1\n"
                ".instagram.com\tTRUE\t/\tTRUE\t2000000000\tds_user_id\t11111\n",
                encoding="utf-8"
            )
            cookie2 = temp_path / "cookies_acc2.txt"
            cookie2.write_text(
                "# Netscape HTTP Cookie File\n"
                ".instagram.com\tTRUE\t/\tTRUE\t2000000000\tsessionid\tsess_test_2\n"
                ".instagram.com\tTRUE\t/\tTRUE\t2000000000\tds_user_id\t22222\n",
                encoding="utf-8"
            )

            # Temporarily point pool to temp dir
            original_dir = settings.COOKIES_DIR
            settings.COOKIES_DIR = temp_path
            pool = AccountPoolManager()

            try:
                self.assertEqual(pool.total_count, 2)
                self.assertEqual(pool.healthy_count, 2)

                # Acquire first account
                acc1 = await pool.acquire_account()
                self.assertIsNotNone(acc1)
                self.assertIn("cookies_acc", acc1.name)

                # Test 429 rate limit triggers 30m cooldown
                pool.mark_rate_limited(acc1, cooldown_seconds=1800)
                self.assertTrue(acc1.is_cooling_down)
                self.assertEqual(pool.healthy_count, 1)

                # Next acquire should pick the healthy account (acc2)
                acc2 = await pool.acquire_account()
                self.assertIsNotNone(acc2)
                self.assertNotEqual(acc1.name, acc2.name)

                summary = pool.get_status_summary()
                self.assertEqual(summary["total_accounts"], 2)
                self.assertEqual(summary["healthy_accounts"], 1)
                self.assertEqual(summary["cooldown_accounts"], 1)

            finally:
                settings.COOKIES_DIR = original_dir

    async def test_10_inline_deep_link_base64(self):
        """Test base64 URL encoding and decoding for inline mode deep links."""
        import base64
        sample_url = "https://www.instagram.com/reel/DdU06IuI45U/?stkn=test123"
        b64_url = base64.urlsafe_b64encode(sample_url.encode()).decode().rstrip("=")

        # Verify decode
        padded = b64_url + "=" * ((4 - len(b64_url) % 4) % 4)
        restored = base64.urlsafe_b64decode(padded.encode()).decode()
        self.assertEqual(sample_url, restored)

    async def test_11_story_profile_daily_limits(self):
        """Test daily distinct profile limits for story viewing and dynamic settings."""
        import random
        test_uid = random.randint(20000000, 29999999)
        async with get_db_session() as session:
            await crud.get_or_create_user(session, telegram_id=test_uid, default_daily_quota=50)

            # Limit is 3 distinct profiles
            max_limit = 3

            # 1. View profile 1 (@user_a)
            can_v, count, already = await crud.check_can_view_story_profile(session, test_uid, "user_a", max_allowed=max_limit)
            self.assertTrue(can_v)
            self.assertFalse(already)
            today_str = crud.get_utc_now().strftime("%Y-%m-%d")
            await crud.record_story_profile_view(session, test_uid, "user_a", today_str)

            # 2. View profile 1 again (@user_a) -> Should be allowed and marked already_viewed
            can_v, count, already = await crud.check_can_view_story_profile(session, test_uid, "user_a", max_allowed=max_limit)
            self.assertTrue(can_v)
            self.assertTrue(already)

            # 3. View profile 2 (@user_b)
            can_v, count, already = await crud.check_can_view_story_profile(session, test_uid, "user_b", max_allowed=max_limit)
            self.assertTrue(can_v)
            await crud.record_story_profile_view(session, test_uid, "user_b", today_str)

            # 4. View profile 3 (@user_c)
            can_v, count, already = await crud.check_can_view_story_profile(session, test_uid, "user_c", max_allowed=max_limit)
            self.assertTrue(can_v)
            await crud.record_story_profile_view(session, test_uid, "user_c", today_str)

            # 5. View profile 4 (@user_d) -> Should be BLOCKED because 3 distinct profiles reached!
            can_v, count, already = await crud.check_can_view_story_profile(session, test_uid, "user_d", max_allowed=max_limit)
            self.assertFalse(can_v)
            self.assertEqual(count, 3)

            # But profile 1 (@user_a) can still be re-viewed today!
            can_v, count, already = await crud.check_can_view_story_profile(session, test_uid, "user_a", max_allowed=max_limit)
            self.assertTrue(can_v)

    async def test_12_story_monitoring_and_quotas(self):
        """Test story monitoring subscriptions, capacity limits, and quota consumption."""
        import random
        test_uid = random.randint(30000000, 39999999)
        async with get_db_session() as session:
            await crud.get_or_create_user(session, telegram_id=test_uid, default_daily_quota=20)

            # Set dynamic story monitor settings
            await crud.set_system_setting(session, "story_monitor_quota_cost", 5)
            await crud.set_system_setting(session, "max_monitored_profiles_per_user", 2)
            await crud.set_system_setting(session, "story_quota_cost", 3)
            await crud.set_system_setting(session, "max_story_profiles_per_day", 4)

            dyn = await crud.get_dynamic_story_settings(session)
            self.assertEqual(dyn["story_monitor_quota_cost"], 5)
            self.assertEqual(dyn["max_monitored_profiles_per_user"], 2)
            self.assertEqual(dyn["story_quota_cost"], 3)
            self.assertEqual(dyn["max_story_profiles_per_day"], 4)

            # Monitor target 1: consumes 5 quota
            has_q = await crud.consume_download_quota(session, test_uid, amount=dyn["story_monitor_quota_cost"])
            self.assertTrue(has_q)
            m1 = await crud.add_story_monitor(session, test_uid, "natgeo")
            self.assertIsNotNone(m1)
            self.assertTrue(m1.is_active)

            # Monitor target 2: consumes 5 quota
            has_q = await crud.consume_download_quota(session, test_uid, amount=dyn["story_monitor_quota_cost"])
            self.assertTrue(has_q)
            m2 = await crud.add_story_monitor(session, test_uid, "instagram")
            self.assertIsNotNone(m2)

            # Verify active list
            user_mons = await crud.get_user_active_monitors(session, test_uid)
            self.assertEqual(len(user_mons), 2)

            # Grouped query for background worker
            all_targets = await crud.get_all_active_monitored_targets(session)
            self.assertIn("natgeo", all_targets)
            self.assertIn("instagram", all_targets)
            self.assertIn(test_uid, all_targets["natgeo"])

            # Test updating story IDs
            await crud.update_monitor_stories(session, "natgeo", ["story_1", "story_2"])
            m1_updated = await crud.get_user_monitor(session, test_uid, "natgeo")
            self.assertIn("story_1", m1_updated.last_story_ids)
            self.assertEqual(m1_updated.last_story_count, 2)

            # Test removing monitor
            removed = await crud.remove_story_monitor(session, test_uid, "natgeo")
            self.assertTrue(removed)
            user_mons_after = await crud.get_user_active_monitors(session, test_uid)
            self.assertEqual(len(user_mons_after), 1)

            # Stats
            stats = await crud.get_story_monitoring_stats(session)
            self.assertGreaterEqual(stats["total_monitors"], 1)

    async def test_08_cookie_parsing_and_error_handling(self):
        """Test cookie parsing, disabling broken accounts, and alert dispatch."""
        from bot.downloader.account_pool import account_pool, AccountSession

        # Test cookie string parsing (header format)
        cookie_str = "sessionid=123456789%3Aabcdef; ds_user_id=123456789; csrftoken=abcxyz;"
        ok, msg, fname = account_pool.save_cookie_content(cookie_str, filename_hint="unit_test_acc")
        self.assertTrue(ok)
        self.assertIsNotNone(fname)
        self.assertTrue((settings.COOKIES_DIR / fname).exists())

        # Test JSON cookie parsing
        json_str = '[{"name": "sessionid", "value": "test_json_session", "domain": ".instagram.com"}, {"name": "ds_user_id", "value": "987654"}]'
        ok2, msg2, fname2 = account_pool.save_cookie_content(json_str, filename_hint="unit_test_json")
        self.assertTrue(ok2)
        self.assertTrue((settings.COOKIES_DIR / fname2).exists())

        # Test failure marking and auto-disabling on critical error
        test_session = AccountSession(file_path=settings.COOKIES_DIR / fname, name=fname)
        self.assertFalse(test_session.is_disabled)

        # Non-critical failure 1
        await account_pool.mark_failed(test_session, reason="Network timeout")
        self.assertFalse(test_session.is_disabled)
        self.assertEqual(test_session.consecutive_errors, 1)

        # Critical failure (checkpoint/login_required)
        await account_pool.mark_failed(test_session, reason="login_required: user session invalid")
        self.assertTrue(test_session.is_disabled)
        self.assertIn("login_required", test_session.error_reason)

        # Cleanup created test files
        for f in [fname, fname2]:
            p = settings.COOKIES_DIR / f
            if p.exists():
                p.unlink()

    async def test_09_backup_and_restore(self):
        """Test backup zip creation and restoration in an isolated temp directory."""
        import sqlite3
        import tempfile
        import zipfile
        import bot.services.backup as backup_mod

        with tempfile.TemporaryDirectory() as tmp_str:
            tmp_dir = Path(tmp_str)
            orig_data_dir = settings.DATA_DIR
            orig_cookies_dir = settings.COOKIES_DIR
            orig_backup_dir = backup_mod.BACKUP_DIR

            settings.DATA_DIR = tmp_dir
            settings.COOKIES_DIR = tmp_dir / "cookies"
            settings.COOKIES_DIR.mkdir(parents=True, exist_ok=True)
            backup_mod.BACKUP_DIR = tmp_dir / "backups"

            try:
                # Seed a minimal valid SQLite database with a users table
                sample_db = tmp_dir / "bot.db"
                conn = sqlite3.connect(str(sample_db))
                try:
                    conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, telegram_id INTEGER)")
                    conn.execute("INSERT INTO users (telegram_id) VALUES (123456)")
                    conn.commit()
                finally:
                    conn.close()

                zip_path = backup_mod.create_backup_zip()
                self.assertTrue(zip_path.exists())
                self.assertTrue(zip_path.stat().st_size > 0)

                with zipfile.ZipFile(zip_path, "r") as zf:
                    names = zf.namelist()
                    self.assertIn("metadata.json", names)
                    self.assertIn("bot.db", names)

                ok, msg = backup_mod.restore_backup_zip(zip_path)
                self.assertTrue(ok, msg)
                self.assertIn("موفقیت", msg)
            finally:
                settings.DATA_DIR = orig_data_dir
                settings.COOKIES_DIR = orig_cookies_dir
                backup_mod.BACKUP_DIR = orig_backup_dir

    async def test_10_categorized_downloads_and_summary(self):
        """Test categorized download queries and CSV export retrieval."""
        import random
        test_uid = random.randint(10000000, 99999999)
        async with get_db_session() as session:
            await crud.get_or_create_user(session, test_uid)

            # Insert sample downloads of different types
            d1 = await crud.create_download(session, user_id=test_uid, chat_id=test_uid, url="https://instagram.com/reel/1", content_type="reel", shortcode="r1")
            await crud.update_download_status(session, d1.id, "COMPLETED", file_id="vid_file_123", file_size=1024000)

            d2 = await crud.create_download(session, user_id=test_uid, chat_id=test_uid, url="https://instagram.com/p/2", content_type="post", shortcode="p2")
            await crud.update_download_status(session, d2.id, "COMPLETED", file_id="photo_file_123", file_size=512000)

            d3 = await crud.create_download(session, user_id=test_uid, chat_id=test_uid, url="https://instagram.com/stories/test/3", content_type="story", shortcode="s3")
            await crud.update_download_status(session, d3.id, "COMPLETED")

            # Query categorized
            reels, r_count = await crud.get_downloads_categorized(session, content_type="reel")
            self.assertGreaterEqual(r_count, 1)
            self.assertTrue(any(r.shortcode == "r1" for r in reels))

            posts, p_count = await crud.get_downloads_categorized(session, content_type="post")
            self.assertGreaterEqual(p_count, 1)

            # Summary
            summary = await crud.get_downloads_summary(session)
            self.assertGreaterEqual(summary["reel"], 1)
            self.assertGreaterEqual(summary["post"], 1)
            self.assertGreaterEqual(summary["story"], 1)

            # Export query
            all_dl = await crud.get_all_downloads_for_export(session)
            self.assertGreaterEqual(len(all_dl), 3)

    async def test_11_spotify_url_and_scoring(self):
        """Test Spotify URL extraction, parsing, and candidate match scoring."""
        from bot.downloader.extractor import extract_supported_url, parse_supported_url
        from bot.downloader.spotify import _score_candidate

        track_url = "https://open.spotify.com/track/3wrXeiq1GpagaHBDBDXnTD?si=abc123"
        self.assertEqual(extract_supported_url(f"Check this out: {track_url}"), track_url)
        self.assertEqual(parse_supported_url(track_url), ("spotify", "3wrXeiq1GpagaHBDBDXnTD"))

        intl_url = "https://open.spotify.com/intl-tr/track/0VjIjW4GlUZAMYd2vXMi3b"
        self.assertEqual(parse_supported_url(intl_url), ("spotify", "0VjIjW4GlUZAMYd2vXMi3b"))

        short_url = "https://spotify.link/AbCdEf12"
        self.assertEqual(parse_supported_url(short_url), ("spotify_short", "AbCdEf12"))

        playlist_url = "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M"
        self.assertEqual(parse_supported_url(playlist_url), ("spotify_collection", "playlist:37i9dQZF1DXcBWIGoYBM5M"))

        # Exact Azeri diacritic match scores high
        s_exact = _score_candidate(
            "Nefes & Punhan Piriyev - Qara Qas Qara Goz (Official Video)",
            195,
            "Qara Qaş Qara Göz",
            "Nəfəs, Punhan Piriyev",
            194
        )
        self.assertGreater(s_exact, 0.90)

        # Remix / slowed variant gets strongly penalized vs official
        s_remix = _score_candidate(
            "Nefes - Qara Qas Qara Goz (Slowed + Reverb Remix)",
            220,
            "Qara Qaş Qara Göz",
            "Nəfəs, Punhan Piriyev",
            194
        )
        self.assertLess(s_remix, s_exact - 0.30)

        # Completely different song by same artist must be rejected (0.0)
        s_wrong = _score_candidate(
            "Nefes - Basqa Mahni",
            194,
            "Qara Qaş Qara Göz",
            "Nəfəs",
            194
        )
        self.assertEqual(s_wrong, 0.0)

        # Track with (feat. ...) still matches clean upload title
        s_feat = _score_candidate(
            "The Weeknd - Blinding Lights (Official Audio)",
            200,
            "Blinding Lights (feat. Rosalía)",
            "The Weeknd",
            200
        )
        self.assertGreater(s_feat, 0.85)

        # Phonetic Finglish spelling variants match cleanly
        s_finglish = _score_candidate(
            "Googoosh - Man Amadeam 1978",
            270,
            "Man Amadeham",
            "Googoosh",
            268
        )
        self.assertGreater(s_finglish, 0.80)

        # Artist mismatch rejected when require_artist=True
        s_wrong_artist = _score_candidate(
            "Andy - Shaghayegh",
            0,
            "Shaghayegh",
            "Dariush",
            280,
            require_artist=True
        )
        self.assertEqual(s_wrong_artist, 0.0)

    async def test_12_multiplatform_detection_and_colored_ui(self):
        """Test smart auto-detection for all 6 platforms, colored buttons, and inline token store."""
        from bot.downloader.extractor import extract_supported_url, parse_supported_url
        from bot.utils.keyboards import (
            get_main_keyboard, get_help_inline_keyboard,
            get_platforms_keyboard, get_admin_main_keyboard, _HAS_IKB_STYLE
        )
        from bot.handlers.inline import register_inline_url, resolve_inline_token

        cases = [
            ("https://www.instagram.com/reel/DcoCDxTIqfV/", "reel", "DcoCDxTIqfV"),
            ("https://open.spotify.com/track/3wrXeiq1GpagaHBDBDXnTD?si=1", "spotify", "3wrXeiq1GpagaHBDBDXnTD"),
            ("https://www.tiktok.com/@kmlivingtexas/video/7713318587926105375", "tiktok", "7713318587926105375"),
            ("https://vm.tiktok.com/ZM8AbCdEf/", "tiktok", "ZM8AbCdEf"),
            ("https://www.pinterest.com/pin/142567144449189274/", "pinterest", "142567144449189274"),
            ("https://pin.it/4aBcDeF", "pinterest", "4aBcDeF"),
            ("https://soundcloud.com/jabeja/shadmehr-aghili-taghdir", "soundcloud", None),
            ("https://soundcloud.com/artist/sets/my-playlist", "soundcloud_collection", None),
            ("https://on.soundcloud.com/AbCd123", "soundcloud", "s_AbCd123"),
            ("https://www.reddit.com/r/nextfuckinglevel/comments/1yn8tzh/title/", "reddit", "1yn8tzh"),
            ("https://www.reddit.com/r/aww/s/AbCdEf1234", "reddit", "s_AbCdEf1234"),
            ("https://redd.it/1yn9b8e", "reddit", "1yn9b8e"),
            ("music:1440857781", "music", "1440857781"),
            ("@natgeo", "profile", "natgeo"),
        ]
        for raw, exp_type, exp_id in cases:
            ext = extract_supported_url(f"look: {raw}" if raw.startswith("http") else raw)
            self.assertIsNotNone(ext, f"Failed extracting {raw}")
            ct, sc = parse_supported_url(ext)
            self.assertEqual(ct, exp_type, f"Wrong type for {raw}: got {ct}")
            if exp_id is not None:
                self.assertEqual(sc, exp_id, f"Wrong id for {raw}: got {sc}")

        # Inline short-token store roundtrip
        long_sc_url = "https://soundcloud.com/jabeja/shadmehr-aghili-taghdir?utm_source=clipboard&utm_medium=text"
        tok = register_inline_url(long_sc_url)
        self.assertEqual(len(tok), 12)
        self.assertEqual(resolve_inline_token(tok), long_sc_url)

        # Colored keyboards build cleanly with ultra-minimal 3-button main menu & account hub
        from bot.utils.keyboards import get_account_menu_keyboard
        main_kb = get_main_keyboard()
        acc_kb = get_account_menu_keyboard()
        help_kb = get_help_inline_keyboard()
        plat_kb = get_platforms_keyboard("tiktok")
        admin_kb = get_admin_main_keyboard()
        self.assertEqual(len(main_kb.keyboard), 2)
        self.assertEqual(sum(len(r) for r in main_kb.keyboard), 3)
        acc_cbs = [b.callback_data for r in acc_kb.inline_keyboard for b in r if b.callback_data]
        self.assertIn("open_user_settings", acc_cbs)
        self.assertIn("acc_history", acc_cbs)
        self.assertIn("open_support", acc_cbs)
        self.assertGreaterEqual(len(help_kb.inline_keyboard), 2)
        self.assertGreaterEqual(len(plat_kb.inline_keyboard), 3)
        self.assertEqual(len(admin_kb.inline_keyboard), 5)
        from bot.utils.keyboards import get_admin_hub_keyboard
        hub_cbs = {
            b.callback_data
            for h in ("users", "comms", "settings", "system")
            for row in get_admin_hub_keyboard(h).inline_keyboard
            for b in row if b.callback_data
        }
        for req_cb in (
            "admin_users", "admin_groups", "admin_exemptions",
            "admin_tickets", "admin_broadcast", "admin_channels", "admin_daily_report",
            "admin_platforms", "admin_cookies", "admin_quota_settings", "admin_story_settings",
            "admin_archive", "admin_backup", "admin_monitoring",
        ):
            self.assertIn(req_cb, hub_cbs)
        if _HAS_IKB_STYLE:
            styles = [b.style for row in help_kb.inline_keyboard for b in row if getattr(b, "style", None)]
            self.assertIn("primary", styles)
            self.assertIn("success", styles)

    async def test_13_platform_controls_group_settings_and_cleanup(self):
        """Test per-platform toggles/stats, per-group settings, and stale disk cleanup."""
        import os
        import random
        import tempfile
        import time
        from pathlib import Path
        from bot.services.cleanup import cleanup_downloads_dir

        async with get_db_session() as session:
            # 1. Platform toggle ON/OFF
            await crud.set_platform_enabled(session, "reddit", False)
            self.assertFalse(await crud.is_platform_enabled(session, "reddit"))
            await crud.set_platform_enabled(session, "reddit", True)
            self.assertTrue(await crud.is_platform_enabled(session, "reddit"))
            self.assertEqual(crud.content_type_to_platform("tiktok"), "tiktok")
            self.assertEqual(crud.content_type_to_platform("reel"), "instagram")
            self.assertEqual(crud.content_type_to_platform("music"), "spotify")

            # 2. Platform stats & percentages sum sanity
            pstats = await crud.get_platform_stats(session)
            self.assertIn("counts", pstats)
            self.assertIn("percentages", pstats)
            for plat in crud.PLATFORM_CONTENT_TYPES:
                self.assertIn(plat, pstats["counts"])
                self.assertIn(plat, pstats["percentages"])

            # 3. Real per-group settings & download counter
            gid = -random.randint(100000000, 999999999)
            await crud.get_or_create_group(session, gid, title="Test Group")
            gs = await crud.get_group_settings(session, gid)
            self.assertTrue(gs["is_active"])
            self.assertTrue(gs["clean_mode"])
            self.assertFalse(gs["show_buttons"])

            await crud.update_group_settings(session, gid, is_active=False, clean_mode=False, show_buttons=True)
            gs2 = await crud.get_group_settings(session, gid)
            self.assertFalse(gs2["is_active"])
            self.assertFalse(gs2["clean_mode"])
            self.assertTrue(gs2["show_buttons"])

            await crud.increment_group_download(session, gid)
            gs3 = await crud.get_group_settings(session, gid)
            self.assertEqual(gs3["download_count"], 1)

        # 4. Stale disk cleanup removes old dirs/files and spares fresh ones
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            old_dir = tpath / "job_old"
            old_dir.mkdir()
            old_file = old_dir / "leftover.mp4"
            old_file.write_bytes(b"x" * 2048)
            old_ts = time.time() - 7200
            os.utime(old_file, (old_ts, old_ts))
            os.utime(old_dir, (old_ts, old_ts))

            fresh_dir = tpath / "job_fresh"
            fresh_dir.mkdir()
            fresh_file = fresh_dir / "active.mp4"
            fresh_file.write_bytes(b"y" * 1024)

            removed, freed = cleanup_downloads_dir(target_dir=tpath, max_age_seconds=3600)
            self.assertEqual(removed, 1)
            self.assertGreaterEqual(freed, 2048)
            self.assertFalse(old_dir.exists())
            self.assertTrue(fresh_dir.exists())

    async def test_14_dual_archive_and_video_compression(self):
        """Test dual archive config, DB persistence, backup failover, and FFmpeg compression."""
        import subprocess
        import tempfile
        from pathlib import Path
        import imageio_ffmpeg
        from bot.services.archive import (
            get_archive_config, set_archive_channel,
            should_archive_content, copy_from_archive_failover,
        )
        from bot.downloader.video_optimizer import compress_video_under_limit

        # 1. Dual channel config + story privacy exclusion
        await set_archive_channel("primary", -1001111111111, "Primary Test")
        await set_archive_channel("backup", -1002222222222, "Backup Test")
        cfg = await get_archive_config()
        self.assertEqual(cfg["primary_id"], -1001111111111)
        self.assertEqual(cfg["backup_id"], -1002222222222)
        self.assertTrue(should_archive_content(cfg, "reel"))
        self.assertTrue(should_archive_content(cfg, "spotify"))
        self.assertFalse(should_archive_content(cfg, "story"))

        # 2. Save permanent ArchivedMedia + verify backup failover when primary fails
        async with get_db_session() as session:
            arch = await crud.save_archived_media(
                session=session,
                cache_key="reel:ARCHIVE_UNIT_1",
                content_type="reel",
                media_data=[{"type": "video", "file_id": "fid_123", "file_size": 50000}],
                caption="Test archive caption",
                primary_channel_id=-1001111111111,
                primary_message_ids=[42],
                backup_channel_id=-1002222222222,
                backup_message_ids=[99],
                total_size=50000,
            )
            stats = await crud.get_archive_stats(session)
            self.assertGreaterEqual(stats["count"], 1)

        calls = []

        class _FakeBot:
            async def copy_message(self, chat_id, from_chat_id, message_id, **kwargs):
                calls.append((from_chat_id, message_id))
                if from_chat_id == -1001111111111:
                    raise RuntimeError("Primary message deleted")
                return type("Msg", (), {"message_id": 123})()

        ok = await copy_from_archive_failover(_FakeBot(), 555, arch, caption="ok")
        self.assertTrue(ok)
        self.assertEqual(calls, [(-1001111111111, 42), (-1002222222222, 99)])

        # Clean up test archive settings
        await set_archive_channel("primary", None, "")
        await set_archive_channel("backup", None, "")

        # 3. Real FFmpeg smart video compression check
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "sample.mp4"
            ffmpeg_bin = imageio_ffmpeg.get_ffmpeg_exe()
            subprocess.run(
                [
                    ffmpeg_bin, "-y",
                    "-f", "lavfi", "-i", "testsrc=duration=2:size=640x360:rate=15",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                    "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac",
                    str(src),
                ],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=30
            )
            out = await compress_video_under_limit(
                src, known_duration=2.0, target_bytes=200_000, max_bytes=400_000
            )
            self.assertIsNotNone(out)
            self.assertTrue(out.exists() and 10_000 < out.stat().st_size <= 400_000)

        # 4. In-bot API_ID / API_HASH masking & safe .env updater (allowlist + newline guard)
        from bot.services.archive import mask_secret, update_env_key
        self.assertEqual(mask_secret("0123456789abcdef0123456789abcdef"), "0123••••••••••••cdef")
        with tempfile.TemporaryDirectory() as tmp:
            env_p = Path(tmp) / ".env"
            env_p.write_text("BOT_TOKEN=keep_me\n# comment\nTELEGRAM_API_ID=11111\n", encoding="utf-8")
            self.assertFalse(update_env_key("BOT_TOKEN", "hacked", env_path=env_p))
            self.assertTrue(update_env_key("TELEGRAM_API_ID", "99999\nEVIL=1", env_path=env_p))
            self.assertTrue(update_env_key("TELEGRAM_API_HASH", "a" * 32, env_path=env_p))
            content = env_p.read_text(encoding="utf-8")
            self.assertIn("BOT_TOKEN=keep_me", content)
            self.assertIn("# comment", content)
            self.assertIn("TELEGRAM_API_ID=99999EVIL=1", content)
            self.assertNotIn("\nEVIL=1", content)
            self.assertIn(f"TELEGRAM_API_HASH={'a' * 32}", content)

        # 5. Channel ID normalization (strips hidden RTL chars & adds -100 prefix) + auto-compress toggle
        from bot.services.archive import channel_id_candidates, is_auto_compress_enabled, toggle_auto_compress
        cands = channel_id_candidates("\u200f 1234567890 \u200e")
        self.assertIn(1234567890, cands)
        self.assertIn(-1001234567890, cands)
        self.assertEqual(channel_id_candidates("-1009876543210")[0], -1009876543210)
        before_c = await is_auto_compress_enabled()
        toggled_c = await toggle_auto_compress()
        self.assertEqual(toggled_c, not before_c)
        self.assertEqual(await toggle_auto_compress(), before_c)

        # 6. Circuit breaker puts dead channels in cooldown so bot never stalls
        from bot.services.archive import (
            is_channel_in_cooldown, record_channel_failure, record_channel_success
        )
        dead_cid = -1007777777777
        record_channel_success(dead_cid)
        self.assertFalse(is_channel_in_cooldown(dead_cid))
        record_channel_failure(dead_cid, "Bad Request: chat not found")
        self.assertTrue(is_channel_in_cooldown(dead_cid))
        record_channel_success(dead_cid)
        self.assertFalse(is_channel_in_cooldown(dead_cid))

    async def test_15_backup_preserves_archive_channels(self):
        """Verify WAL-safe backup/restore preserves archive channel settings across restores."""
        import tempfile
        from pathlib import Path
        from bot.services import backup as backup_mod
        from bot.services.archive import get_archive_config, set_archive_channel

        await set_archive_channel("primary", -1003333333333, "Persisted Primary")
        await set_archive_channel("backup", -1004444444444, "Persisted Backup")

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            orig_backup_dir = backup_mod.BACKUP_DIR
            orig_cookies_dir = settings.COOKIES_DIR
            backup_mod.BACKUP_DIR = tdir
            settings.COOKIES_DIR = tdir / "empty_cookies"
            settings.COOKIES_DIR.mkdir()
            try:
                zpath = backup_mod.create_backup_zip(tdir / "arch_test.zip")
                # Clear settings on live DB, then restore backup!
                await set_archive_channel("primary", None, "")
                await set_archive_channel("backup", None, "")
                ok, msg = backup_mod.restore_backup_zip(zpath)
                self.assertTrue(ok, msg)
                self.assertIn("2 کانال", msg)
                cfg = await get_archive_config()
                self.assertEqual(cfg["primary_id"], -1003333333333)
                self.assertEqual(cfg["backup_id"], -1004444444444)
            finally:
                backup_mod.BACKUP_DIR = orig_backup_dir
                settings.COOKIES_DIR = orig_cookies_dir
                await set_archive_channel("primary", None, "")
                await set_archive_channel("backup", None, "")


    async def test_16_mtproto_uploader(self):
        """Test pure-Python MTProto 2GB uploader readiness, attributes, fallback, and empty file_id handling."""
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from telethon.tl.types import DocumentAttributeAudio, DocumentAttributeFilename, DocumentAttributeVideo
        from bot.services.mtproto_uploader import (
            MTProtoUploader,
            is_telethon_installed,
            _build_media_attributes,
            MTPROTO_MAX_BYTES,
        )
        from bot.queue.manager import DownloadQueueManager

        # 1. Telethon library is installed & max cap is ~2 GB
        self.assertTrue(is_telethon_installed())
        self.assertGreater(MTPROTO_MAX_BYTES, 1_900_000_000)

        # 2. _build_media_attributes builds streaming video & audio metadata
        vid_item = SimpleNamespace(
            media_type="video",
            duration=125.4,
            width=1080,
            height=1920,
            file_path=Path("clip.mp4"),
            title=None,
            performer=None,
        )
        v_attrs = _build_media_attributes(vid_item, send_as_file=False)
        self.assertEqual(len(v_attrs), 2)
        self.assertIsInstance(v_attrs[0], DocumentAttributeVideo)
        self.assertTrue(v_attrs[0].supports_streaming)
        self.assertEqual((v_attrs[0].duration, v_attrs[0].w, v_attrs[0].h), (125, 1080, 1920))
        self.assertIsInstance(v_attrs[1], DocumentAttributeFilename)
        doc_attrs = _build_media_attributes(vid_item, send_as_file=True)
        self.assertEqual(len(doc_attrs), 1)
        self.assertIsInstance(doc_attrs[0], DocumentAttributeFilename)

        aud_item = SimpleNamespace(
            media_type="audio",
            duration=210.2,
            file_path=Path("song.mp3"),
            title="Test Song",
            performer="Test Artist",
        )
        a_attrs = _build_media_attributes(aud_item, send_as_file=False)
        self.assertEqual(len(a_attrs), 2)
        self.assertIsInstance(a_attrs[0], DocumentAttributeAudio)
        self.assertEqual(a_attrs[0].duration, 210)
        self.assertTrue(a_attrs[0].title.startswith("Test Song"))
        self.assertEqual(a_attrs[0].performer, "Test Artist")
        self.assertIsInstance(a_attrs[1], DocumentAttributeFilename)

        # 3. Readiness checks & graceful fallback when API_ID / API_HASH are missing
        uploader = MTProtoUploader()
        fake_cfg_empty = {"api_id": "", "api_hash": "", "local_api_url": ""}
        fake_cfg_valid = {"api_id": "1234567", "api_hash": "a1b2c3d4e5f60718293a4b5c6d7e8f90", "local_api_url": ""}
        orig_token = settings.BOT_TOKEN
        try:
            with patch("bot.services.mtproto_uploader.get_telegram_api_config", AsyncMock(return_value=fake_cfg_empty)):
                self.assertFalse(await uploader.is_ready())
                ok, recs = await uploader.upload_and_deliver_large(None, SimpleNamespace(), SimpleNamespace(), "reel:X")
                self.assertFalse(ok)
                self.assertEqual(recs, [])

            settings.BOT_TOKEN = "123456:TESTTOKEN_FORMAT"
            with patch("bot.services.mtproto_uploader.get_telegram_api_config", AsyncMock(return_value=fake_cfg_valid)):
                self.assertTrue(await uploader.is_ready())

            # Invalid API_HASH length rejected
            fake_cfg_bad = {"api_id": "1234567", "api_hash": "short", "local_api_url": ""}
            with patch("bot.services.mtproto_uploader.get_telegram_api_config", AsyncMock(return_value=fake_cfg_bad)):
                self.assertFalse(await uploader.is_ready())
        finally:
            settings.BOT_TOKEN = orig_token

        # 4. _send_cached_media returns False cleanly for empty file_id (MTProto archive records)
        qm = DownloadQueueManager()
        qm.bot = object()
        fake_job = SimpleNamespace(
            chat_id=123,
            content_type="reel",
            media_format="video",
            send_as_file=False,
            include_caption=True,
            shortcode="BIG1",
        )
        fake_archived = SimpleNamespace(
            media_data_json='[{"type": "video", "file_id": "", "file_size": 70000000}]',
            caption="Big MTProto Video",
            content_type="reel",
            audio_file_id=None,
        )
        self.assertFalse(await qm._send_cached_media(fake_job, fake_archived))

    async def test_17_branding_and_admin_activity(self):
        """Test dynamic bot username branding on titles/filenames and admin monitors + activity feed."""
        import random
        from pathlib import Path
        from types import SimpleNamespace
        from telethon.tl.types import DocumentAttributeAudio, DocumentAttributeFilename
        from bot.utils.telegram_helpers import brand_title, brand_filename
        from bot.services.mtproto_uploader import _build_media_attributes
        from bot.utils.keyboards import get_admin_main_keyboard

        orig_uname = settings.BOT_USERNAME
        try:
            settings.BOT_USERNAME = "testbot_dl"

            # 1. Title branding (matches user screenshot: "Sedaye To - @bot") + no double-branding
            self.assertEqual(brand_title("Sedaye To"), "Sedaye To - @testbot_dl")
            self.assertEqual(brand_title("Sedaye To - @testbot_dl"), "Sedaye To - @testbot_dl")
            long_t = brand_title("A" * 160, max_len=64)
            self.assertLessEqual(len(long_t), 64)
            self.assertTrue(long_t.endswith(" - @testbot_dl"))

            # 2. Filename branding keeps extension & strips invalid chars + no double-branding
            self.assertEqual(brand_filename("Sedaye To.mp3"), "Sedaye To - @testbot_dl.mp3")
            self.assertEqual(brand_filename("clip:hd?.mp4"), "clip_hd - @testbot_dl.mp4")
            self.assertEqual(brand_filename("Sedaye To - @testbot_dl.mp3"), "Sedaye To - @testbot_dl.mp3")

            # 3. MTProto attributes include branded title & DocumentAttributeFilename
            aud = SimpleNamespace(
                media_type="audio",
                duration=219,
                file_path=Path("Sedaye To.mp3"),
                file_name="Sedaye To.mp3",
                title="Sedaye To",
                performer="Sattar",
            )
            attrs = _build_media_attributes(aud, send_as_file=False)
            self.assertTrue(any(isinstance(a, DocumentAttributeAudio) and a.title == "Sedaye To - @testbot_dl" for a in attrs))
            self.assertTrue(any(isinstance(a, DocumentAttributeFilename) and a.file_name == "Sedaye To - @testbot_dl.mp3" for a in attrs))
        finally:
            settings.BOT_USERNAME = orig_uname

        # 4. Admin main keyboard exposes Story Monitors & Activity Center buttons
        kb = get_admin_main_keyboard()
        cbs = [b.callback_data for row in kb.inline_keyboard for b in row if b.callback_data]
        self.assertIn("admin_story_monitors", cbs)
        self.assertIn("admin_activity", cbs)

        # 5. Admin Story Monitors (list, grouped by page, search, remove) + Unified Activity Feed
        u1 = random.randint(10000000, 99999999)
        u2 = random.randint(10000000, 99999999)
        target_page = f"mon_test_{random.randint(1000, 9999)}"
        async with get_db_session() as session:
            await crud.get_or_create_user(session, u1, username="alice_mon", first_name="Alice")
            await crud.get_or_create_user(session, u2, username="bob_mon", first_name="Bob")
            m1 = await crud.add_story_monitor(session, u1, target_page, initial_story_ids=["111", "222"])
            await crud.add_story_monitor(session, u2, target_page, initial_story_ids=["111"])
            await crud.record_story_profile_view(session, u1, target_page, "2026-12-20")
            await crud.log_admin_action(session, u1, "test_activity_action", "ok")

            rows, total = await crud.get_story_monitors_admin(session, active_only=True, query=target_page)
            self.assertEqual(total, 2)
            usernames = {u.username for _, u in rows if u}
            self.assertEqual(usernames, {"alice_mon", "bob_mon"})

            groups, gtotal = await crud.get_story_monitors_grouped_by_page(session, limit=50)
            matched = [g for g in groups if g["target_username"] == target_page]
            self.assertEqual(len(matched), 1)
            self.assertEqual(matched[0]["count"], 2)

            removed = await crud.admin_remove_story_monitor_by_id(session, m1.id)
            self.assertIsNotNone(removed)
            self.assertEqual(removed[0], target_page)

            # Confirm active filter now shows 1, all shows 2
            _, act_cnt = await crud.get_story_monitors_admin(session, active_only=True, query=target_page)
            _, all_cnt = await crud.get_story_monitors_admin(session, active_only=False, query=target_page)
            self.assertEqual(act_cnt, 1)
            self.assertEqual(all_cnt, 2)

            # Unified activity feed & counts across all tables
            counts = await crud.get_activity_summary_counts(session)
            self.assertGreaterEqual(counts["monitors_total"], 2)
            self.assertGreaterEqual(counts["story_views"], 1)
            self.assertGreaterEqual(counts["admin_logs"], 1)

            all_events, ev_total = await crud.get_unified_activity_feed(session, category="all", limit=20)
            self.assertGreaterEqual(ev_total, 3)
            kinds = {e["kind"] for e in all_events}
            self.assertTrue("monitor" in kinds or "story_view" in kinds or "admin_log" in kinds)

            mon_events, _ = await crud.get_unified_activity_feed(session, category="monitors", limit=10)
            self.assertTrue(any(e["target"] == target_page for e in mon_events))


if __name__ == "__main__":
    unittest.main()

