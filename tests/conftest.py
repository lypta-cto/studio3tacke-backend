import os
from collections.abc import AsyncGenerator

import pytest

# Settings are read at import time, so the environment has to be ready first
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://app:app@localhost:5433/app_test")
os.environ.setdefault("SECRET_KEY", "test-secret-key-that-is-long-enough-for-validation")
os.environ.setdefault("ENVIRONMENT", "local")
# The real app is invitation only; the suite opens the door so it can create
# the accounts it tests with. The closed case has a test of its own.
os.environ.setdefault("SIGNUP_OPEN", "true")

from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy import event  # noqa: E402
from sqlalchemy.ext.asyncio import (  # noqa: E402
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.database import finish, get_session  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Base  # noqa: E402

# SQLite keeps the suite dependency-free; swap in Postgres when a test needs it
TEST_DATABASE_URL = "sqlite+aiosqlite:///:memory:"


@pytest.fixture
async def engine():
    engine = create_async_engine(TEST_DATABASE_URL, connect_args={"check_same_thread": False})

    # SQLite ignores foreign keys (RESTRICT, CASCADE) unless this is switched
    # on per connection. Postgres enforces them, so the suite should too.
    @event.listens_for(engine.sync_engine, "connect")
    def _enforce_foreign_keys(dbapi_connection, _record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)

    yield engine
    await engine.dispose()


@pytest.fixture
async def session(engine) -> AsyncGenerator[AsyncSession, None]:
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async with maker() as session:
        yield session


@pytest.fixture
async def client(session: AsyncSession) -> AsyncGenerator[AsyncClient, None]:
    async def override_get_session() -> AsyncGenerator[AsyncSession, None]:
        # Like the real one: a refused request leaves nothing behind
        try:
            yield session
            await finish(session)
            await session.commit()
        except Exception:
            await session.rollback()
            raise

    app.dependency_overrides[get_session] = override_get_session

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        yield client

    app.dependency_overrides.clear()
