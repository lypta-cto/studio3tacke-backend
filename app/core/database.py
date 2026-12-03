from collections.abc import AsyncGenerator

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import settings

# On Vercel every warm function instance would keep its own pool of five, and
# instances come and go on their own — on a B1ms server shared with Positive
# Vibes (~35 usable connections) that adds up fast. Without a pool, a request
# opens one connection and closes it when it is done.
_pool = {"poolclass": NullPool} if settings.ON_VERCEL else {"pool_pre_ping": True}

engine = create_async_engine(str(settings.DATABASE_URL), echo=settings.DEBUG, **_pool)

SessionLocal = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,  # keeps ORM objects usable after commit in request handlers
    autoflush=False,
)


async def get_session() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI dependency. Commits on success, rolls back on any exception."""
    async with SessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
