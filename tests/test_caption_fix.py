import asyncio
import sys
sys.stdout.reconfigure(encoding='utf-8')
from bot.database.session import async_session_maker
from bot.database.models import Download, MediaCache
from bot.database import crud
from sqlalchemy import select

async def run_tests():
    print("Testing caption retrieval & fallback logic...")
    async with async_session_maker() as session:
        # Test 1: Check create_download_record with caption
        dl1 = await crud.create_download_record(
            session=session,
            user_id=123456789,
            chat_id=123456789,
            url="https://www.instagram.com/reel/TEST_CAPTION_1/",
            shortcode="TEST_CAPTION_1",
            content_type="reel",
            caption="This is a test caption"
        )
        assert dl1.caption == "This is a test caption", f"Failed caption assignment: {dl1.caption}"
        print("✓ Test 1 Passed: create_download_record saves caption properly.")

        # Test 2: Simulate cache hit where DL has no caption initially, but MediaCache has it
        dl2 = await crud.create_download_record(
            session=session,
            user_id=123456789,
            chat_id=123456789,
            url="https://www.instagram.com/reel/TEST_CAPTION_2/",
            shortcode="TEST_CAPTION_2",
            content_type="reel",
            caption=None
        )
        await crud.save_media_cache(
            session=session,
            cache_key="reel:TEST_CAPTION_2",
            content_type="reel",
            media_data=[{"type": "video", "file_id": "vid123"}],
            caption="Cached caption from Instagram",
            ttl_seconds=3600
        )

        # Now test update_download_status with caption
        await crud.update_download_status(
            session=session,
            download_id=dl2.id,
            status="COMPLETED",
            caption="Cached caption from Instagram"
        )
        reloaded_dl2 = await crud.get_download_by_id(session, dl2.id)
        assert reloaded_dl2.caption == "Cached caption from Instagram", f"Failed: {reloaded_dl2.caption}"
        print("✓ Test 2 Passed: update_download_status preserves caption on cache hit.")

        # Test 3: Test fallback when dl.caption is None
        dl3 = await crud.create_download_record(
            session=session,
            user_id=123456789,
            chat_id=123456789,
            url="https://www.instagram.com/reel/TEST_CAPTION_2/",
            shortcode="TEST_CAPTION_2",
            content_type="reel",
            caption=None
        )
        # Check that fallback can find it from MediaCache or dl2
        cached = await crud.get_cached_media(session, f"reel:{dl3.shortcode}")
        assert cached and cached.caption == "Cached caption from Instagram"
        print("✓ Test 3 Passed: MediaCache fallback retrieves caption for un-populated download records.")

        # Cleanup test records
        await session.delete(dl1)
        await session.delete(dl2)
        await session.delete(dl3)
        cache_entry = (await session.execute(select(MediaCache).where(MediaCache.cache_key == "reel:TEST_CAPTION_2"))).scalar_one_or_none()
        if cache_entry:
            await session.delete(cache_entry)
        await session.commit()
        print("✓ All caption tests passed cleanly!")

if __name__ == "__main__":
    asyncio.run(run_tests())
