"""Database-authoritative UTC time for persisted scheduling and age decisions."""

from datetime import datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from framework.database.connection import get_database


async def utc_now_naive(session: AsyncSession | None = None) -> datetime:
    """Read the server clock in the existing UTC-naive storage representation."""
    if session is None:
        db = await get_database()
        async with db.async_session_factory() as owned_session:
            return await utc_now_naive(owned_session)
    return (await session.execute(text("SELECT clock_timestamp() AT TIME ZONE 'UTC'"))).scalar_one()
