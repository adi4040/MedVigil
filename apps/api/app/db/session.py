import logging
from collections.abc import AsyncGenerator
from functools import lru_cache
from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import sessionmaker

from app.core.config import settings

logger = logging.getLogger(__name__)

# Create async engine with connection pooling
async_engine = create_async_engine(
    settings.get_async_database_url(),
    echo=settings.DEBUG,
    pool_pre_ping=True,
    pool_size=10,
    max_overflow=20,
)

# Async session factory
async_session_factory = async_sessionmaker(
    bind=async_engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autocommit=False,
    autoflush=False,
)


@lru_cache(maxsize=1)
def get_paradedb_session_factory() -> async_sessionmaker[AsyncSession]:
    """Lazily create an async sessionmaker for the ParadeDB BM25 replica."""
    paradedb_engine = create_async_engine(
        settings.get_async_paradedb_url(),
        echo=settings.DEBUG,
        pool_pre_ping=True,
        pool_size=5,
        max_overflow=10,
    )
    return async_sessionmaker(
        bind=paradedb_engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autocommit=False,
        autoflush=False,
    )


async def _yield_async_session(
    factory: async_sessionmaker[AsyncSession],
) -> AsyncGenerator[AsyncSession, None]:
    async with factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI dependency that yields an active async database session."""
    async for session in _yield_async_session(async_session_factory):
        yield session


async def get_paradedb() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI dependency that yields an async session bound to ParadeDB."""
    async for session in _yield_async_session(get_paradedb_session_factory()):
        yield session


@lru_cache(maxsize=1)
def get_sync_session_factory() -> sessionmaker:
    """Lazily create a sync SQLAlchemy sessionmaker for Celery worker processes."""
    sync_url = settings.get_sync_database_url().strip()
    if sync_url.startswith("postgres://"):
        sync_url = sync_url.replace("postgres://", "postgresql+psycopg://", 1)
    elif sync_url.startswith("postgresql://"):
        sync_url = sync_url.replace("postgresql://", "postgresql+psycopg://", 1)

    sync_engine = create_engine(
        sync_url,
        echo=settings.DEBUG,
        pool_pre_ping=True,
        pool_size=5,
        max_overflow=10,
    )
    return sessionmaker(
        bind=sync_engine,
        expire_on_commit=False,
        autocommit=False,
        autoflush=False,
    )
