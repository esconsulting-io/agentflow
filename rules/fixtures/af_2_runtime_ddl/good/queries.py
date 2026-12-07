"""Reads only. A docstring may say CREATE TABLE when it documents the migration that owns it."""

from sqlalchemy import text

CREATED_RECENTLY = "created within the last day"  # words, not DDL


async def recent_runs(session):
    return await session.execute(text("SELECT id FROM runs ORDER BY created_at DESC LIMIT 50"))
