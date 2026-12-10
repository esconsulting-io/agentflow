"""Runs across a tenant's conversations, for the admin run list: a store module of functions, not database methods."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import desc, func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from framework.database.base import ConversationRunData
from framework.database.conversation_pages import ConversationPagePosition
from framework.database.legacy_offset import with_legacy_offset
from framework.database.migration_models import ConversationRun
from framework.utils.db_session import session_scope

if TYPE_CHECKING:
    from framework.database.postgresql import PostgreSQLDatabase


async def list_all_conversation_runs(
    db: PostgreSQLDatabase,
    *,
    status: str | None = None,
    since: datetime | None = None,
    limit: int = 50,
    after: ConversationPagePosition | None = None,
    legacy_offset: int = 0,
    session: AsyncSession | None = None,
) -> list[ConversationRunData]:
    """List runs across tenant conversations, newest first, after ``after`` (or ``legacy_offset`` rows in)."""
    async with session_scope(db, session) as read_session:
        stmt = select(ConversationRun).order_by(desc(ConversationRun.updated_at), desc(ConversationRun.id))
        stmt = stmt.limit(limit)
        if after is not None:
            stmt = stmt.where(tuple_(ConversationRun.updated_at, ConversationRun.id) < (after.updated_at, after.id))
        if status:
            stmt = stmt.where(ConversationRun.status == status)
        if since is not None:
            stmt = stmt.where(ConversationRun.started_at >= since)
        result = await read_session.execute(with_legacy_offset(stmt, legacy_offset))
        return [db._conversation_run_to_data(run) for run in result.scalars().all()]


async def count_all_conversation_runs(
    db: PostgreSQLDatabase,
    *,
    status: str | None = None,
    since: datetime | None = None,
    session: AsyncSession | None = None,
) -> int:
    """Count runs across tenant conversations."""
    async with session_scope(db, session) as read_session:
        stmt = select(func.count()).select_from(ConversationRun)
        if status:
            stmt = stmt.where(ConversationRun.status == status)
        if since is not None:
            stmt = stmt.where(ConversationRun.started_at >= since)
        return int((await read_session.execute(stmt)).scalar_one())
