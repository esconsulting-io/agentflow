"""Periodic reconciliation for active goal continuations that never fired."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

import sqlalchemy as sa

from config.settings import GOAL_CONTINUATION_RECONCILE_LIMIT, GOAL_CONTINUATION_STALE_AFTER_SECONDS
from framework.database.connection import get_database
from framework.goals.models import GOAL_ACTIVE_STATUSES, GoalCheckpoint, GoalContinuationData
from framework.logging.enhanced_logger import get_logger
from framework.services.goal_service import GoalService, GoalServiceError, GoalVersionConflictError
from framework.utils.datetime_utils import utc_now_naive

logger = get_logger()

_ACTOR_ID = "goal_continuation_reconciler"
_SUMMARY = "A durable goal wait appears stale."
_STATUS_MESSAGE = (
    "A durable wait for this goal appears stale, so I stopped waiting automatically. "
    "Review the goal and continue or set a new wait."
)


@dataclass(frozen=True, slots=True)
class GoalContinuationReconciliationResult:
    """Outcome counters for one stale-continuation sweep."""

    scanned: int
    closed: int
    checkpointed: int


async def reconcile_stale_goal_continuations(
    *,
    stale_after_seconds: int = GOAL_CONTINUATION_STALE_AFTER_SECONDS,
    limit: int = GOAL_CONTINUATION_RECONCILE_LIMIT,
) -> GoalContinuationReconciliationResult:
    """Close stale active continuations and surface a visible goal checkpoint.

    The worker intentionally closes only rows that individually exceeded the stale
    horizon. Other concurrent waits stay open.
    """
    if stale_after_seconds <= 0 or limit <= 0:
        return GoalContinuationReconciliationResult(scanned=0, closed=0, checkpointed=0)

    candidates = await _list_stale_active_continuations(
        stale_after_seconds=stale_after_seconds,
        limit=limit,
    )
    closed = 0
    checkpointed = 0
    for continuation in candidates:
        closed_continuation = await GoalService.close_continuation(continuation.id, status="failed")
        if closed_continuation is None:
            continue
        closed += 1

        snapshot = await GoalService.get_goal(continuation.goal_id)
        if snapshot is None or snapshot.goal.status not in GOAL_ACTIVE_STATUSES:
            continue
        if snapshot.goal.status == "blocked":
            continue
        try:
            await GoalService.record_checkpoint(
                snapshot.goal.id,
                GoalCheckpoint(
                    expected_version=snapshot.goal.version,
                    outcome="block",
                    actor_type="system",
                    actor_id=_ACTOR_ID,
                    summary=_SUMMARY,
                    status_message=_STATUS_MESSAGE,
                    idempotency_key=f"goal_continuation_stale:{continuation.id}:{continuation.goal_version}",
                    metadata={
                        "continuation_id": continuation.id,
                        "continuation_goal_version": continuation.goal_version,
                        "continuation_health_check_at": continuation.health_check_at.isoformat()
                        if continuation.health_check_at is not None
                        else None,
                        "stale_after_seconds": stale_after_seconds,
                    },
                ),
            )
            checkpointed += 1
        except (GoalServiceError, GoalVersionConflictError) as exc:
            logger.info(
                "Skipped stale goal continuation checkpoint",
                event="goal_continuation_stale_checkpoint_skipped",
                data={
                    "goal_id": continuation.goal_id,
                    "continuation_id": continuation.id,
                    "reason": type(exc).__name__,
                },
            )

    return GoalContinuationReconciliationResult(
        scanned=len(candidates),
        closed=closed,
        checkpointed=checkpointed,
    )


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


def _active_status_sql() -> str:
    return "(" + ", ".join(f"'{status}'" for status in sorted(GOAL_ACTIVE_STATUSES)) + ")"


__all__ = [
    "GoalContinuationReconciliationResult",
    "reconcile_stale_goal_continuations",
]
