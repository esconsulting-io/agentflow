"""Database-authoritative UTC time for persisted scheduling and age decisions.

The process-local clock helpers live in ``framework.utils.datetime_utils``; this module only reads the
database server clock, so every replica decides ages and deadlines against one clock.
"""

from datetime import datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.database.connection import get_database


async def now_naive(session: AsyncSession | None = None) -> datetime:
    """Read the database server clock as a UTC-naive datetime (DATA-2: naive columns only)."""
    if session is None:
        db = await get_database()
        async with db.async_session_factory() as owned_session:
            return await now_naive(owned_session)
    return (await session.execute(text("SELECT clock_timestamp() AT TIME ZONE 'UTC'"))).scalar_one()


async def utc_now(session: AsyncSession | None = None) -> datetime:
    """Read the server clock as an aware UTC datetime, for timestamptz columns."""
    if session is None:
        db = await get_database()
        async with db.async_session_factory() as owned_session:
            return await utc_now(owned_session)
    return (await session.execute(text("SELECT clock_timestamp()"))).scalar_one()
