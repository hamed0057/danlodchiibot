from contextlib import asynccontextmanager
from typing import AsyncGenerator
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from bot.config import settings

_is_sqlite = settings.DATABASE_URL.strip().lower().startswith("sqlite")

engine = create_async_engine(
    settings.DATABASE_URL,
    echo=False,
    future=True,
    pool_pre_ping=True,
    connect_args={"timeout": 20} if _is_sqlite else {}
)

if _is_sqlite:
    @event.listens_for(engine.sync_engine, "connect")
    def set_sqlite_pragma(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=20000")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA cache_size=-64000")
        cursor.close()

async_session_maker = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autocommit=False,
    autoflush=False
)

@asynccontextmanager
async def get_db_session() -> AsyncGenerator[AsyncSession, None]:
    """Provide a transactional scope around a series of operations."""
    async with async_session_maker() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise

async def init_db():
    from bot.database.models import Base
    async with engine.begin() as conn:
        if _is_sqlite:
            await conn.execute(text("PRAGMA journal_mode=WAL;"))
            await conn.execute(text("PRAGMA busy_timeout=20000;"))
            await conn.execute(text("PRAGMA synchronous=NORMAL;"))
        await conn.run_sync(Base.metadata.create_all)
        migrations = [
            "ALTER TABLE users ADD COLUMN is_exempt_from_force_join BOOLEAN DEFAULT 0",
            "ALTER TABLE users ADD COLUMN send_as_file BOOLEAN DEFAULT 0",
            "ALTER TABLE users ADD COLUMN include_caption BOOLEAN DEFAULT 1",
            "ALTER TABLE users ADD COLUMN default_format VARCHAR(20) DEFAULT 'video'",
            "ALTER TABLE downloads ADD COLUMN caption TEXT",
            "ALTER TABLE groups ADD COLUMN clean_mode BOOLEAN DEFAULT 1",
            "ALTER TABLE groups ADD COLUMN show_buttons BOOLEAN DEFAULT 0",
        ]
        for mig in migrations:
            try:
                await conn.execute(text(mig))
            except Exception:
                pass  # Column already exists
