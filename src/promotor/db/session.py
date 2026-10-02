"""Engine and session construction (architecture §2, §18). Frozen.

Services never commit: they take an `AsyncSession` and flush. The caller that opened the session
owns the transaction — a request (`api/deps.py`) or a worker task (`session_scope`) — so a change
and the outbox rows and audit records it causes commit together (architecture §8.2).
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from promotor.config import Settings

SessionFactory = async_sessionmaker[AsyncSession]


def create_engine(settings: Settings, **overrides: Any) -> AsyncEngine:
    """An async engine on psycopg 3.

    Prepared statements are disabled so the engine works through Neon's pooled (PgBouncer)
    endpoint; `pool_pre_ping` replaces connections Neon dropped while its compute was suspended.
    """
    options: dict[str, Any] = {
        "pool_pre_ping": True,
        "connect_args": {"prepare_threshold": None},
    }
    options.update(overrides)
    return create_async_engine(settings.database_url, **options)


def create_sessionmaker(engine: AsyncEngine) -> SessionFactory:
    return async_sessionmaker(engine, expire_on_commit=False)


@asynccontextmanager
async def session_scope(sessionmaker: SessionFactory) -> AsyncIterator[AsyncSession]:
    """One transaction: commit on success, roll back on any exception."""
    async with sessionmaker() as session:
        try:
            yield session
        except BaseException:
            await session.rollback()
            raise
        else:
            await session.commit()


async def wait_for_database(
    engine: AsyncEngine, *, attempts: int = 5, delay_seconds: float = 1.0
) -> None:
    """Open a connection, retrying while the database wakes up (architecture §18).

    Neon may suspend idle compute, so the first connection after a pause can fail or be slow.
    """
    for attempt in range(1, attempts + 1):
        try:
            async with engine.connect() as connection:
                await connection.execute(text("SELECT 1"))
            return
        except OperationalError:
            if attempt == attempts:
                raise
            await asyncio.sleep(delay_seconds * attempt)
