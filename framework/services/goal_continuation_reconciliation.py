"""Periodic reconciliation for active goal continuations that never fired."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import sqlalchemy as sa

from config.settings import (
    GOAL_ATTENTION_NUDGE_AFTER_SECONDS,
    GOAL_CONTINUATION_RECONCILE_LIMIT,
    GOAL_CONTINUATION_STALE_AFTER_SECONDS,
)
from framework.database.connection import get_database
from framework.goals.models import GOAL_ACTIVE_STATUSES, GoalContinuationData
from framework.logging.enhanced_logger import get_logger
from framework.services.goal_service import GoalService, GoalServiceError
from framework.services.goal_wake import WakeReason, wake_goal
from framework.utils.datetime_utils import utc_now_naive

logger = get_logger()


@dataclass(frozen=True, slots=True)
class GoalContinuationReconciliationResult:
    """Outcome counters for one stale-continuation sweep."""

    scanned: int
    closed: int
    reassessed: int
    orphaned_waits: int = 0
    overdue_deadlines: int = 0


async def reconcile_stale_goal_continuations(
    *,
    attention_nudge_after_seconds: int = GOAL_ATTENTION_NUDGE_AFTER_SECONDS,
    stale_after_seconds: int = GOAL_CONTINUATION_STALE_AFTER_SECONDS,
    limit: int = GOAL_CONTINUATION_RECONCILE_LIMIT,
) -> GoalContinuationReconciliationResult:
    """Close stale active continuations and surface a visible goal checkpoint.

    The worker intentionally closes only rows that individually exceeded the stale
    horizon. Other concurrent waits stay open.
    """
    if limit <= 0:
        return GoalContinuationReconciliationResult(
            scanned=0,
            closed=0,
            reassessed=0,
            orphaned_waits=0,
            overdue_deadlines=0,
        )

    candidates: list[GoalContinuationData] = []
    if stale_after_seconds > 0:
        candidates = await _list_stale_active_continuations(
            stale_after_seconds=stale_after_seconds,
            limit=limit,
        )
    remaining_limit = max(0, limit - len(candidates))
    deadline_goal_ids = await _list_overdue_goal_ids(limit=remaining_limit)
    candidate_goal_ids = {item.goal_id for item in candidates}
    deadline_goal_ids = [goal_id for goal_id in deadline_goal_ids if goal_id not in candidate_goal_ids]
    remaining_limit = max(0, remaining_limit - len(deadline_goal_ids))
    orphaned_goal_ids: list[str] = []
    if attention_nudge_after_seconds > 0:
        orphaned_goal_ids = await _list_waiting_goals_without_active_continuations(
            attention_nudge_after_seconds=attention_nudge_after_seconds,
            limit=remaining_limit,
        )
    closed = 0
    reassessed = 0
    for continuation in candidates:
        snapshot = await GoalService.get_goal(continuation.goal_id)
        if snapshot is None or snapshot.goal.status not in GOAL_ACTIVE_STATUSES:
            continue
        if snapshot.goal.status == "blocked":
            continue
        if await _run_wake(
            goal_id=continuation.goal_id,
            reason=WakeReason.WAIT_STALE,
            payload={
                "wait_summary": continuation.summary,
                "wait_kind": continuation.wait_kind,
                "expected_event": continuation.expected_event,
                "expected_fire_at": (
                    continuation.expected_fire_at.isoformat() if continuation.expected_fire_at is not None else None
                ),
            },
            continuation_id=continuation.id,
            event="goal_continuation_stale_reassessment_skipped",
            log_data={
                "goal_id": continuation.goal_id,
                "continuation_id": continuation.id,
            },
        ):
            closed += 1
            reassessed += 1

    overdue_deadlines = 0
    for goal_id in deadline_goal_ids:
        snapshot = await GoalService.get_goal(goal_id)
        if snapshot is None or snapshot.goal.status not in GOAL_ACTIVE_STATUSES:
            continue
        if snapshot.goal.status == "blocked":
            continue
        overdue_deadlines += 1
        if snapshot.goal.deadline_at is None:
            raise GoalServiceError(f"Overdue goal {snapshot.goal.id} is missing deadline_at")
        if await _run_wake(
            goal_id=snapshot.goal.id,
            reason=WakeReason.DEADLINE_OVERDUE,
            payload={"deadline_at": snapshot.goal.deadline_at.isoformat()},
            event="goal_deadline_reassessment_skipped",
            log_data={"goal_id": goal_id},
        ):
            reassessed += 1

    orphaned_waits = 0
    for goal_id in orphaned_goal_ids:
        snapshot = await GoalService.get_goal(goal_id)
        if snapshot is None or snapshot.goal.status != "waiting":
            continue
        orphaned_waits += 1
        if await _run_wake(
            goal_id=snapshot.goal.id,
            reason=WakeReason.ORPHANED_WAIT,
            payload={
                "goal_version": snapshot.goal.version,
                "status_message": snapshot.goal.current_status_message,
            },
            event="goal_orphaned_wait_reassessment_skipped",
            log_data={"goal_id": goal_id},
        ):
            reassessed += 1

    return GoalContinuationReconciliationResult(
        scanned=len(candidates) + len(deadline_goal_ids) + len(orphaned_goal_ids),
        closed=closed,
        reassessed=reassessed,
        orphaned_waits=orphaned_waits,
        overdue_deadlines=overdue_deadlines,
    )


async def _run_wake(
    *,
    goal_id: str,
    reason: WakeReason,
    payload: dict[str, Any],
    continuation_id: str | None = None,
    event: str,
    log_data: dict[str, str],
) -> bool:
    try:
        result = await wake_goal(
            goal_id,
            reason=reason,
            payload=payload,
            continuation_id=continuation_id,
        )
    except (ConnectionError, GoalServiceError, OSError, RuntimeError, TimeoutError, TypeError, ValueError) as exc:
        logger.warning(
            "Skipped goal reassessment after progress follow-up failed",
            event=event,
            data={**log_data, "reason": type(exc).__name__},
        )
        return False
    return result.record is None or result.record.event_type == "continuation_requested"


async def _list_stale_active_continuations(*, stale_after_seconds: int, limit: int) -> list[GoalContinuationData]:
    now = utc_now_naive()
    legacy_cutoff = now - timedelta(seconds=stale_after_seconds)
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                f"""
                SELECT c.*
                FROM goal_continuations c
                JOIN goal_runs g ON g.id = c.goal_id
                WHERE c.status = 'active'
                  AND (
                    c.health_check_at <= :now
                    OR (c.health_check_at IS NULL AND c.created_at <= :legacy_cutoff)
                  )
                  AND g.archived_at IS NULL
                  AND g.status IN {_active_status_sql()}
                ORDER BY COALESCE(c.health_check_at, c.created_at) ASC, c.created_at ASC
                LIMIT :limit
                """
            ),
            {"now": now, "legacy_cutoff": legacy_cutoff, "limit": limit},
        )
        rows = result.mappings().all()
        await session.commit()
    return [GoalService._continuation_from_row(row) for row in rows]


async def _list_overdue_goal_ids(*, limit: int) -> list[str]:
    """Find active goals whose deadline passed without a later goal update."""
    if limit <= 0:
        return []
    now = utc_now_naive()
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                f"""
                SELECT g.id
                FROM goal_runs g
                WHERE g.deadline_at IS NOT NULL
                  AND g.deadline_at < :now
                  AND g.updated_at <= g.deadline_at
                  AND g.archived_at IS NULL
                  AND g.status IN {_active_status_sql()}
                ORDER BY g.deadline_at ASC, g.updated_at ASC
                LIMIT :limit
                """
            ),
            {"now": now, "limit": limit},
        )
        rows = result.mappings().all()
        await session.commit()
    return [str(row["id"]) for row in rows]


async def _list_waiting_goals_without_active_continuations(
    *,
    attention_nudge_after_seconds: int,
    limit: int,
) -> list[str]:
    """Find user-attention waits due for a nudge. Artifact waits are intentionally excluded for now."""
    if limit <= 0:
        return []
    cutoff = utc_now_naive() - timedelta(seconds=attention_nudge_after_seconds)
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                """
                SELECT g.id
                FROM goal_runs g
                WHERE g.status = 'waiting'
                  AND g.archived_at IS NULL
                  AND g.updated_at <= :cutoff
                  AND NOT (
                    COALESCE(jsonb_typeof(g.extra_metadata->'waiting_on_artifact') = 'object', false)
                    AND g.extra_metadata->'waiting_on_artifact'->>'goal_version' = g.version::text
                  )
                  AND NOT EXISTS (
                    SELECT 1
                    FROM goal_continuations c
                    WHERE c.goal_id = g.id
                      AND c.status = 'active'
                  )
                ORDER BY g.updated_at ASC
                LIMIT :limit
                """
            ),
            {"cutoff": cutoff, "limit": limit},
        )
        rows = result.mappings().all()
        await session.commit()
    return [str(row["id"]) for row in rows]


def _active_status_sql() -> str:
    return "(" + ", ".join(f"'{status}'" for status in sorted(GOAL_ACTIVE_STATUSES)) + ")"


__all__ = [
    "GoalContinuationReconciliationResult",
    "reconcile_stale_goal_continuations",
]
