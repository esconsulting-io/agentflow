"""Owner-scoped batch job listing, paged by keyset on ``(created_at, id)``."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa

from agentflow_core.database.connection import get_database
from agentflow_core.database.legacy_offset import legacy_offset_sql
from agentflow_core.utils.db_session import session_scope

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True)
class JobListPosition:
    """The last job of a ``list_jobs`` page: its timezone-aware ``created_at`` and ``id``."""

    created_at: datetime
    id: str


async def list_jobs(
    *,
    user_id: str | None,
    status: str | None = None,
    operation: str | None = None,
    conversation_id: str | None = None,
    after: JobListPosition | None = None,
    limit: int = 100,
    legacy_offset: int = 0,
    session: AsyncSession | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Jobs owned by a user, newest first, after ``after`` (keyset on ``created_at, id``), with the filtered total."""
    clauses = ["created_by_user_id IS NOT DISTINCT FROM :user_id"]
    params: dict[str, Any] = {"user_id": user_id, "limit": limit, "legacy_offset": legacy_offset}
    if status:
        clauses.append("status = :status")
        params["status"] = status
    if operation:
        clauses.append("operation = :operation")
        params["operation"] = operation
    if conversation_id is not None:
        clauses.append("metadata->'config'->>'conversation_id' = :conversation_id")
        params["conversation_id"] = conversation_id
    where_clause = " AND ".join(clauses)
    page_clause = where_clause
    if after is not None:
        page_clause += " AND (created_at, id) < (:after_created_at, :after_id)"
        params["after_created_at"] = after.created_at
        params["after_id"] = after.id

    db = await get_database()
    async with session_scope(db, session) as session:
        total_result = await session.execute(
            sa.text(f"SELECT COUNT(*) FROM batch_jobs WHERE {where_clause}"),  # noqa: S608  # QRY-5[literal-fragment]: `where_clause` joins literal status/tenant predicates; values bind as params
            params,
        )
        total = int(total_result.scalar() or 0)
        result = await session.execute(
            sa.text(
                f"""
                SELECT id, created_by_user_id, status,
                       total_items, processed_items, created_at,
                       started_at, claim_started_at, heartbeat_at,
                       lease_expires_at, completed_at, error, metadata
                FROM batch_jobs
                WHERE {page_clause}
                ORDER BY created_at DESC, id DESC
                LIMIT :limit{legacy_offset_sql(legacy_offset)}
                """  # noqa: S608  # QRY-5[literal-fragment]: `page_clause` joins literal status/tenant/keyset predicates, then the fixed legacy-offset literal; values bind as params
            ),
            params,
        )
        return [dict(row._mapping) for row in result.fetchall()], total
