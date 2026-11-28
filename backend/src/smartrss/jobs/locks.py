"""PostgreSQL advisory-lock helpers with strict connection-pool safety (§8.2, W-17)."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

logger = logging.getLogger(__name__)

LOCK_SCHEDULER = 0x5352_0001
LOCK_REAPER = 0x5352_0002
LOCK_RUN_ONCE = 0x5352_0003
LOCK_LLM_SLOT = 0x5352_0004
LOCK_PROMPT_SEED = 0x5352_0005
LOCK_INTEREST_PROFILE = 0x5352_0006


async def advisory_xact_lock(session: AsyncSession, key: int) -> None:
    """Acquire a blocking transaction-scoped advisory lock (released on commit/rollback)."""
    await session.execute(sa.text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})


async def try_advisory_xact_lock(session: AsyncSession, key: int) -> bool:
    """Acquire a transaction-scoped advisory lock (auto-released on commit/rollback)."""
    result = await session.execute(sa.text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": key})
    return bool(result.scalar_one())


@asynccontextmanager
async def advisory_session_lock(engine: AsyncEngine, key: int) -> AsyncIterator[bool]:
    """Acquire a session-level advisory lock on a dedicated checked-out AsyncConnection.

    Commits immediately after acquiring (and after releasing) because session-level
    advisory locks persist across transaction commits. This prevents the checked-out
    connection from remaining 'idle in transaction' during long LLM calls or batch runs
    and protects against idle_in_transaction_session_timeout (W-17).
    """
    async with engine.connect() as conn:
        result = await conn.execute(sa.text("SELECT pg_try_advisory_lock(:key)"), {"key": key})
        acquired = bool(result.scalar_one())
        # Session-level advisory locks survive commit; end autobegun tx so conn is 'idle' (W-17).
        await conn.commit()
        try:
            yield acquired
        finally:
            if acquired:
                try:
                    await conn.execute(sa.text("SELECT pg_advisory_unlock(:key)"), {"key": key})
                    await conn.commit()
                except Exception:
                    logger.warning(
                        "Failed to release advisory lock %s; invalidating connection", hex(key)
                    )
                    await conn.invalidate()
                except BaseException:
                    await conn.invalidate()
                    raise
