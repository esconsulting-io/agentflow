"""
Durable storage operations for scheduled agent wake-ups.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import json
from typing import Any, Literal

import sqlalchemy as sa

from framework.context.tool_context import get_auth_principal
from framework.database.connection import get_database
from framework.identity.principal import AuthenticatedPrincipal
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
    "id, conversation_id, tool_call_id, note, "
    "scheduled_seconds, run_at, status, attempts, max_attempts, "
    "claimed_at, completed_at, last_error, funding_policy, principal_snapshot, created_at, updated_at"
)

WakeupFundingPolicy = Literal["principal", "system"]
WAKEUP_CONVERSATION_ACCESS_LEVEL = "viewer"


def _principal_snapshot(
    principal: AuthenticatedPrincipal | None,
    funding_policy: WakeupFundingPolicy,
) -> dict[str, Any] | None:
    if funding_policy == "system":
        if principal is not None:
            raise ValueError("system-funded wakeups must not persist a principal")
        return None
    if funding_policy != "principal":
        raise ValueError("funding_policy must be 'principal' or 'system'")
    if principal is None:
        raise ValueError("principal-funded wakeups require an authenticated principal")
    return {
        "identity": principal.identity.model_dump(mode="json", exclude_computed_fields=True),
        "credential_identity": (
            principal.credential_identity.model_dump(mode="json", exclude_computed_fields=True)
            if principal.credential_identity
            else None
        ),
        "delegated_actor": (
            principal.delegated_actor.model_dump(mode="json", exclude_computed_fields=True)
            if principal.delegated_actor
            else None
        ),
        "required_conversation_access": WAKEUP_CONVERSATION_ACCESS_LEVEL,
    }


@asynccontextmanager
async def _wakeup_session() -> AsyncIterator[Any]:
    db = await get_database()
    async with db.async_session_factory() as session:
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
    funding_policy: WakeupFundingPolicy = "principal",
    principal: AuthenticatedPrincipal | None = None,
) -> None:
    """Persist a scheduled wake-up request."""
    if scheduled_seconds < 1:
        raise ValueError("scheduled_seconds must be >= 1")
    if max_attempts < 1:
        raise ValueError("max_attempts must be >= 1")

    normalized_run_at = _require_utc_datetime(run_at, "run_at")
    effective_principal = principal if principal is not None else get_auth_principal()
    snapshot = _principal_snapshot(effective_principal, funding_policy)
    now = datetime.now(timezone.utc)

    async with _wakeup_session() as session:
        try:
            await session.execute(
                sa.text(
                    """
                    INSERT INTO scheduled_wakeups (
                        id, conversation_id, tool_call_id,
                        note, scheduled_seconds, run_at,
                        status, attempts, max_attempts,
                        claimed_at, completed_at, last_error,
                        funding_policy, principal_snapshot,
                        created_at, updated_at
                    )
                    VALUES (
                        :id, :conversation_id, :tool_call_id,
                        :note, :scheduled_seconds, :run_at,
                        :status, 0, :max_attempts,
                        NULL, NULL, NULL,
                        :funding_policy, CAST(:principal_snapshot AS jsonb),
                        :now, :now
                    )
                    """
                ),
                {
                    "id": wakeup_id,
                    "conversation_id": conversation_id,
                    "tool_call_id": tool_call_id,
                    "note": note,
                    "scheduled_seconds": scheduled_seconds,
                    "run_at": normalized_run_at,
                    "status": SCHEDULED_WAKEUP_STATUS_SCHEDULED,
                    "max_attempts": max_attempts,
                    "funding_policy": funding_policy,
                    "principal_snapshot": json.dumps(snapshot) if snapshot is not None else None,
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
                        SELECT id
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
                    WHERE sw.id = candidate.id
                    RETURNING
                        sw.id,
                        sw.conversation_id,
                        sw.tool_call_id,
                        sw.note,
                        sw.scheduled_seconds,
                        sw.run_at,
                        sw.attempts,
                        sw.max_attempts,
                        sw.funding_policy,
                        sw.principal_snapshot,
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
                    WHERE id = :id
                      AND status = :processing_status
                    """
                ),
                {
                    "id": wakeup_id,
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
                    WHERE id = :id
                      AND status = :processing_status
                      AND attempts < max_attempts
                    """
                ),
                {
                    "id": wakeup_id,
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
                    WHERE id = :id
                      AND status = :processing_status
                    """
                ),
                {
                    "id": wakeup_id,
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
        where = "WHERE id = :id"
        params: dict[str, Any] = {"id": wakeup_id}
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


def _scheduled_wakeup_filter_params(
    *,
    status: str | None,
    due_before: datetime | None,
) -> tuple[list[str], dict[str, Any]]:
    clauses: list[str] = []
    params: dict[str, Any] = {}
    if status is not None:
        clauses.append("status = :status")
        params["status"] = status
    if due_before is not None:
        clauses.append("run_at <= :due_before")
        params["due_before"] = _require_utc_datetime(due_before, "due_before")
    return clauses, params


async def list_scheduled_wakeups(
    *,
    status: str | None = SCHEDULED_WAKEUP_STATUS_SCHEDULED,
    due_before: datetime | None = None,
    limit: int,
    offset: int,
) -> list[dict[str, Any]]:
    """List scheduled wakeups across the current tenant database."""
    if limit < 1:
        raise ValueError("limit must be >= 1")
    if offset < 0:
        raise ValueError("offset must be >= 0")

    clauses, params = _scheduled_wakeup_filter_params(status=status, due_before=due_before)
    params.update({"limit": limit, "offset": offset})
    where_clause = f"WHERE {' AND '.join(clauses)}" if clauses else ""

    async with _wakeup_session() as session:
        result = await session.execute(
            sa.text(
                f"SELECT {_WAKEUP_COLUMNS} FROM scheduled_wakeups "
                f"{where_clause} "
                "ORDER BY run_at ASC, created_at ASC "
                "LIMIT :limit OFFSET :offset"
            ),
            params,
        )
        return [dict(row._mapping) for row in result.fetchall()]


async def count_scheduled_wakeups(
    *,
    status: str | None = SCHEDULED_WAKEUP_STATUS_SCHEDULED,
    due_before: datetime | None = None,
) -> int:
    """Count scheduled wakeups across the current tenant database."""
    clauses, params = _scheduled_wakeup_filter_params(status=status, due_before=due_before)
    where_clause = f"WHERE {' AND '.join(clauses)}" if clauses else ""

    async with _wakeup_session() as session:
        result = await session.execute(sa.text(f"SELECT COUNT(*) FROM scheduled_wakeups {where_clause}"), params)
        return int(result.scalar() or 0)


async def get_scheduled_wakeup_queue_depth(*, lease_seconds: int) -> dict[str, Any]:
    """Return claimable scheduled-wakeup depth for the current tenant database."""
    if lease_seconds < 1:
        raise ValueError("lease_seconds must be >= 1")
    now = datetime.now(timezone.utc)
    lease_cutoff = now - timedelta(seconds=lease_seconds)

    async with _wakeup_session() as session:
        result = await session.execute(
            sa.text(
                """
                SELECT COUNT(*) AS pending,
                       MIN(run_at) AS oldest_pending_at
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
                """
            ),
            {
                "scheduled_status": SCHEDULED_WAKEUP_STATUS_SCHEDULED,
                "processing_status": SCHEDULED_WAKEUP_STATUS_PROCESSING,
                "now": now,
                "lease_cutoff": lease_cutoff,
            },
        )
        row = result.mappings().one()
        return {
            "pending": int(row["pending"] or 0),
            "oldest_pending_at": row["oldest_pending_at"],
        }


async def update_scheduled_wakeup_due_at(
    *,
    wakeup_id: str,
    conversation_id: str,
    due_at: datetime,
) -> bool:
    """Move a scheduled wakeup that has not started processing."""
    normalized_due_at = _require_utc_datetime(due_at, "due_at")
    now = datetime.now(timezone.utc)

    async with _wakeup_session() as session:
        try:
            result = await session.execute(
                sa.text(
                    """
                    UPDATE scheduled_wakeups
                    SET run_at = :due_at,
                        scheduled_seconds = GREATEST(1, FLOOR(EXTRACT(EPOCH FROM (:due_at - created_at)))::int),
                        updated_at = :now,
                        last_error = NULL
                    WHERE id = :id
                      AND conversation_id = :conversation_id
                      AND status = :scheduled_status
                    """
                ),
                {
                    "id": wakeup_id,
                    "conversation_id": conversation_id,
                    "scheduled_status": SCHEDULED_WAKEUP_STATUS_SCHEDULED,
                    "due_at": normalized_due_at,
                    "now": now,
                },
            )
            await session.commit()
            return (result.rowcount or 0) > 0
        except Exception:
            await session.rollback()
            raise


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
                    WHERE id = :id
                      AND conversation_id = :conversation_id
                      AND status = :scheduled_status
                    """
                ),
                {
                    "cancelled_status": SCHEDULED_WAKEUP_STATUS_CANCELLED,
                    "scheduled_status": SCHEDULED_WAKEUP_STATUS_SCHEDULED,
                    "now": now,
                    "reason": reason,
                    "id": wakeup_id,
                    "conversation_id": conversation_id,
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
    "count_scheduled_wakeups",
    "create_scheduled_wakeup",
    "get_scheduled_wakeup_queue_depth",
    "get_scheduled_wakeup",
    "list_scheduled_wakeups",
    "list_scheduled_wakeups_for_conversation",
    "mark_scheduled_wakeup_completed",
    "mark_scheduled_wakeup_failed",
    "mark_scheduled_wakeup_retry",
    "update_scheduled_wakeup_due_at",
]
