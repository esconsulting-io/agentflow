"""
Durable storage operations for scheduled agent wake-ups.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any

import sqlalchemy as sa

from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

SCHEDULED_WAKEUP_STATUS_SCHEDULED = "scheduled"
SCHEDULED_WAKEUP_STATUS_PROCESSING = "processing"
SCHEDULED_WAKEUP_STATUS_COMPLETED = "completed"
SCHEDULED_WAKEUP_STATUS_FAILED = "failed"
SCHEDULED_WAKEUP_STATUS_CANCELLED = "cancelled"
_ACTIVE_STATUSES = (
    SCHEDULED_WAKEUP_STATUS_SCHEDULED,
    SCHEDULED_WAKEUP_STATUS_PROCESSING,
)

_WAKEUP_COLUMNS = (
    "wakeup_id, conversation_id, tool_call_id, note, "
    "scheduled_seconds, run_at, status, attempts, max_attempts, "
    "claimed_at, completed_at, last_error, created_at, updated_at"
)


@asynccontextmanager
async def _wakeup_session() -> AsyncIterator[Any]:
    db = await get_database()
    factory = getattr(db, "async_session_factory", None)
    if factory is None:
        raise RuntimeError("Scheduled wakeups require a database backend exposing async_session_factory.")
    async with factory() as session:
        yield session


def _require_utc_datetime(value: datetime, field_name: str) -> datetime:
    if not isinstance(value, datetime):
        raise ValueError(f"{field_name} must be a datetime")
    if value.tzinfo is None:
        raise ValueError(f"{field_name} must be timezone-aware")
    return value.astimezone(timezone.utc)


async def create_scheduled_wakeup(
    *,
    wakeup_id: str,
    conversation_id: str,
    tool_call_id: str,
    note: str,
    scheduled_seconds: int,
    run_at: datetime,
    max_attempts: int,
) -> None:
    """Persist a scheduled wake-up request."""
    if scheduled_seconds < 1:
        raise ValueError("scheduled_seconds must be >= 1")
    if max_attempts < 1:
        raise ValueError("max_attempts must be >= 1")

    normalized_run_at = _require_utc_datetime(run_at, "run_at")
    now = datetime.now(timezone.utc)

    async with _wakeup_session() as session:
        try:
            await session.execute(
                sa.text(
                    """
                    INSERT INTO scheduled_wakeups (
                        wakeup_id, conversation_id, tool_call_id,
                        note, scheduled_seconds, run_at,
                        status, attempts, max_attempts,
                        claimed_at, completed_at, last_error,
                        created_at, updated_at
                    )
                    VALUES (
                        :wakeup_id, :conversation_id, :tool_call_id,
                        :note, :scheduled_seconds, :run_at,
                        :status, 0, :max_attempts,
                        NULL, NULL, NULL,
                        :now, :now
                    )
                    """
                ),
                {
                    "wakeup_id": wakeup_id,
                    "conversation_id": conversation_id,
                    "tool_call_id": tool_call_id,
                    "note": note,
                    "scheduled_seconds": scheduled_seconds,
                    "run_at": normalized_run_at,
                    "status": SCHEDULED_WAKEUP_STATUS_SCHEDULED,
                    "max_attempts": max_attempts,
                    "now": now,
                },
            )
            await session.commit()
        except Exception:
            await session.rollback()
            raise


async def claim_due_scheduled_wakeups(
    *,
    limit: int,
    lease_seconds: int,
) -> list[dict[str, Any]]:
    """Claim due scheduled wake-ups for processing."""
    if limit < 1:
        raise ValueError("limit must be >= 1")
    if lease_seconds < 1:
        raise ValueError("lease_seconds must be >= 1")

    now = datetime.now(timezone.utc)
    lease_cutoff = now - timedelta(seconds=lease_seconds)

    async with _wakeup_session() as session:
        try:
            # Stale processing rows that have already exhausted attempts cannot be retried.
            await session.execute(
                sa.text(
                    """
                    UPDATE scheduled_wakeups
                    SET status = :failed_status,
                        completed_at = :now,
                        updated_at = :now,
                        last_error = COALESCE(last_error, :max_attempts_error)
                    WHERE status = :processing_status
                      AND claimed_at IS NOT NULL
                      AND claimed_at <= :lease_cutoff
                      AND attempts >= max_attempts
                    """
                ),
                {
                    "failed_status": SCHEDULED_WAKEUP_STATUS_FAILED,
                    "processing_status": SCHEDULED_WAKEUP_STATUS_PROCESSING,
                    "now": now,
                    "lease_cutoff": lease_cutoff,
                    "max_attempts_error": "Lease expired after max attempts",
                },
            )

            result = await session.execute(
                sa.text(
                    """
                    WITH candidate AS (
                        SELECT wakeup_id
                        FROM scheduled_wakeups
                        WHERE (
                            (status = :scheduled_status AND run_at <= :now)
                            OR (
                                status = :processing_status
                                AND claimed_at IS NOT NULL
                                AND claimed_at <= :lease_cutoff
                            )
                        )
                          AND attempts < max_attempts
                        ORDER BY run_at ASC
                        LIMIT :limit
                        FOR UPDATE SKIP LOCKED
                    )
                    UPDATE scheduled_wakeups sw
                    SET status = :processing_status,
                        claimed_at = :now,
                        attempts = sw.attempts + 1,
                        updated_at = :now,
                        last_error = NULL
                    FROM candidate
                    WHERE sw.wakeup_id = candidate.wakeup_id
                    RETURNING
                        sw.wakeup_id,
                        sw.conversation_id,
                        sw.tool_call_id,
                        sw.note,
                        sw.scheduled_seconds,
                        sw.run_at,
                        sw.attempts,
                        sw.max_attempts,
                        sw.created_at
                    """
                ),
                {
                    "scheduled_status": SCHEDULED_WAKEUP_STATUS_SCHEDULED,
                    "processing_status": SCHEDULED_WAKEUP_STATUS_PROCESSING,
                    "now": now,
                    "lease_cutoff": lease_cutoff,
                    "limit": limit,
                },
            )
            rows = [dict(row._mapping) for row in result.fetchall()]
            await session.commit()
            return rows
        except Exception:
            await session.rollback()
            raise


async def mark_scheduled_wakeup_completed(wakeup_id: str) -> bool:
    """Mark a claimed wake-up as completed."""
    now = datetime.now(timezone.utc)

    async with _wakeup_session() as session:
        try:
            result = await session.execute(
                sa.text(
                    """
                    UPDATE scheduled_wakeups
                    SET status = :completed_status,
                        completed_at = :now,
                        updated_at = :now,
                        last_error = NULL
                    WHERE wakeup_id = :wakeup_id
                      AND status = :processing_status
                    """
                ),
                {
                    "wakeup_id": wakeup_id,
                    "completed_status": SCHEDULED_WAKEUP_STATUS_COMPLETED,
                    "processing_status": SCHEDULED_WAKEUP_STATUS_PROCESSING,
                    "now": now,
                },
            )
            await session.commit()
            return (result.rowcount or 0) > 0
        except Exception:
            await session.rollback()
            raise


async def mark_scheduled_wakeup_retry(
    *,
    wakeup_id: str,
    retry_at: datetime,
    error_message: str,
) -> bool:
    """Return a failed claimed wake-up back to scheduled state."""
    normalized_retry_at = _require_utc_datetime(retry_at, "retry_at")
    now = datetime.now(timezone.utc)

    async with _wakeup_session() as session:
        try:
            result = await session.execute(
                sa.text(
                    """
                    UPDATE scheduled_wakeups
                    SET status = :scheduled_status,
                        run_at = :retry_at,
                        claimed_at = NULL,
                        updated_at = :now,
                        last_error = :error_message
                    WHERE wakeup_id = :wakeup_id
                      AND status = :processing_status
                      AND attempts < max_attempts
                    """
                ),
                {
                    "wakeup_id": wakeup_id,
                    "scheduled_status": SCHEDULED_WAKEUP_STATUS_SCHEDULED,
                    "processing_status": SCHEDULED_WAKEUP_STATUS_PROCESSING,
                    "retry_at": normalized_retry_at,
                    "error_message": error_message,
                    "now": now,
                },
            )
            await session.commit()
            return (result.rowcount or 0) > 0
        except Exception:
            await session.rollback()
            raise


async def mark_scheduled_wakeup_failed(
    *,
    wakeup_id: str,
    error_message: str,
) -> bool:
    """Mark a wake-up as terminally failed."""
    now = datetime.now(timezone.utc)

    async with _wakeup_session() as session:
        try:
            result = await session.execute(
                sa.text(
                    """
                    UPDATE scheduled_wakeups
                    SET status = :failed_status,
                        completed_at = :now,
                        updated_at = :now,
                        last_error = :error_message
                    WHERE wakeup_id = :wakeup_id
                      AND status = :processing_status
                    """
                ),
                {
                    "wakeup_id": wakeup_id,
                    "failed_status": SCHEDULED_WAKEUP_STATUS_FAILED,
                    "processing_status": SCHEDULED_WAKEUP_STATUS_PROCESSING,
                    "error_message": error_message,
                    "now": now,
                },
            )
            await session.commit()
            return (result.rowcount or 0) > 0
        except Exception:
            await session.rollback()
            raise


async def get_scheduled_wakeup(
    *,
    wakeup_id: str,
    conversation_id: str | None = None,
) -> dict[str, Any] | None:
    """Fetch one scheduled wakeup row by ID."""
    async with _wakeup_session() as session:
        where = "WHERE wakeup_id = :wakeup_id"
        params: dict[str, Any] = {"wakeup_id": wakeup_id}
        if conversation_id is not None:
            where += " AND conversation_id = :conversation_id"
            params["conversation_id"] = conversation_id

        result = await session.execute(
            sa.text(f"SELECT {_WAKEUP_COLUMNS} FROM scheduled_wakeups {where}"),
            params,
        )
        row = result.first()
        return dict(row._mapping) if row else None


async def list_scheduled_wakeups_for_conversation(
    *,
    conversation_id: str,
    include_terminal: bool,
    limit: int,
    offset: int,
) -> list[dict[str, Any]]:
    """List scheduled wakeups for one conversation."""
    if limit < 1:
        raise ValueError("limit must be >= 1")
    if offset < 0:
        raise ValueError("offset must be >= 0")

    async with _wakeup_session() as session:
        where = "WHERE conversation_id = :conversation_id"
        params: dict[str, Any] = {
            "conversation_id": conversation_id,
            "limit": limit,
            "offset": offset,
        }

        stmt = sa.text(
            f"SELECT {_WAKEUP_COLUMNS} FROM scheduled_wakeups "
            f"{where}{'' if include_terminal else ' AND status IN :active_statuses'} "
            "ORDER BY run_at ASC, created_at ASC "
            "LIMIT :limit OFFSET :offset"
        )
        if not include_terminal:
            stmt = stmt.bindparams(sa.bindparam("active_statuses", expanding=True))
            params["active_statuses"] = list(_ACTIVE_STATUSES)

        result = await session.execute(stmt, params)
        return [dict(row._mapping) for row in result.fetchall()]


async def cancel_scheduled_wakeup(
    *,
    wakeup_id: str,
    conversation_id: str,
    reason: str,
) -> bool:
    """Cancel a scheduled wakeup if not terminal."""
    now = datetime.now(timezone.utc)

    async with _wakeup_session() as session:
        try:
            result = await session.execute(
                sa.text(
                    """
                    UPDATE scheduled_wakeups
                    SET status = :cancelled_status,
                        completed_at = :now,
                        updated_at = :now,
                        last_error = :reason
                    WHERE wakeup_id = :wakeup_id
                      AND conversation_id = :conversation_id
                      AND status IN :active_statuses
                    """
                ).bindparams(sa.bindparam("active_statuses", expanding=True)),
                {
                    "cancelled_status": SCHEDULED_WAKEUP_STATUS_CANCELLED,
                    "now": now,
                    "reason": reason,
                    "wakeup_id": wakeup_id,
                    "conversation_id": conversation_id,
                    "active_statuses": list(_ACTIVE_STATUSES),
                },
            )
            await session.commit()
            return (result.rowcount or 0) > 0
        except Exception:
            await session.rollback()
            raise


__all__ = [
    "SCHEDULED_WAKEUP_STATUS_CANCELLED",
    "SCHEDULED_WAKEUP_STATUS_COMPLETED",
    "SCHEDULED_WAKEUP_STATUS_FAILED",
    "SCHEDULED_WAKEUP_STATUS_PROCESSING",
    "SCHEDULED_WAKEUP_STATUS_SCHEDULED",
    "cancel_scheduled_wakeup",
    "claim_due_scheduled_wakeups",
    "create_scheduled_wakeup",
    "get_scheduled_wakeup",
    "list_scheduled_wakeups_for_conversation",
    "mark_scheduled_wakeup_completed",
    "mark_scheduled_wakeup_failed",
    "mark_scheduled_wakeup_retry",
]
