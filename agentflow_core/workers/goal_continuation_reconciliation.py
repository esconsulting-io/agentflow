"""Periodic reconciliation for active goal continuations that never fired."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa

from agentflow_core.agents.goal_wake import wake_goal
from agentflow_core.config.settings import (
    GOAL_ATTENTION_NUDGE_AFTER_SECONDS,
    GOAL_ATTENTION_REMINDER_AFTER_SECONDS,
    GOAL_CONTINUATION_RECONCILE_LIMIT,
    GOAL_CONTINUATION_STALE_AFTER_SECONDS,
)
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database import clock as database_clock
from agentflow_core.database.base import ATTENTION_REMINDERS_METADATA_KEY, GOAL_MARKER_SOURCE_TYPE
from agentflow_core.database.connection import get_database
from agentflow_core.goal_runs.goal_service import GoalService
from agentflow_core.goals.conversation_markers import (
    ATTENTION_REMINDER_ACTOR_ID,
    goal_attention_marker_id,
    visible_goal_attention_marker,
)
from agentflow_core.goals.errors import (
    GoalAttentionEpisodeConflictError,
    GoalNotFoundError,
    GoalServiceError,
    GoalVersionConflictError,
)
from agentflow_core.goals.models import GOAL_ACTIVE_STATUSES, GoalCheckpoint, GoalContinuationData, GoalSnapshot
from agentflow_core.goals.store import GoalStore
from agentflow_core.goals.wake_types import WakeReason
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.utils.datetime_utils import as_utc_aware
from agentflow_core.utils.db_session import write_scope

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = get_logger()
_MAX_ATTENTION_REMINDERS = 3


@dataclass(frozen=True, slots=True)
class _AttentionReminderState:
    count: int
    last_sent_at: datetime
    original_status_message: str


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
    attention_reminder_after_seconds: int = GOAL_ATTENTION_REMINDER_AFTER_SECONDS,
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
        candidates = await list_stale_active_continuations(
            stale_after_seconds=stale_after_seconds,
            limit=limit,
        )
    remaining_limit = max(0, limit - len(candidates))
    deadline_goal_ids = await list_overdue_goal_ids(limit=remaining_limit)
    candidate_goal_ids = {item.goal_id for item in candidates}
    deadline_goal_ids = [goal_id for goal_id in deadline_goal_ids if goal_id not in candidate_goal_ids]
    remaining_limit = max(0, remaining_limit - len(deadline_goal_ids))
    attention_reminder_goal_ids: list[str] = []
    if attention_reminder_after_seconds > 0:
        attention_reminder_goal_ids = await list_attention_reminder_goal_ids(
            attention_reminder_after_seconds=attention_reminder_after_seconds,
            limit=remaining_limit,
        )
    remaining_limit = max(0, remaining_limit - len(attention_reminder_goal_ids))
    orphaned_goal_ids: list[str] = []
    if attention_nudge_after_seconds > 0:
        orphaned_goal_ids = await list_waiting_goals_without_active_continuations(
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

    for goal_id in attention_reminder_goal_ids:
        try:
            await _record_attention_reminder(
                goal_id,
                attention_reminder_after_seconds=attention_reminder_after_seconds,
            )
        except (GoalAttentionEpisodeConflictError, GoalVersionConflictError) as exc:
            logger.info(
                "Skipped stale goal attention reminder",
                event="goal_attention_reminder_skipped",
                data={"goal_id": goal_id, "reason": str(exc)},
            )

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
        scanned=len(candidates) + len(deadline_goal_ids) + len(attention_reminder_goal_ids) + len(orphaned_goal_ids),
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
    except (GoalNotFoundError, GoalVersionConflictError, GoalAttentionEpisodeConflictError) as exc:
        logger.warning(
            "Skipped goal reassessment after its goal changed",
            event=event,
            data={**log_data, "reason": type(exc).__name__},
        )
        return False
    return result.record is None or result.record.event_type == "continuation_requested"


async def list_stale_active_continuations(
    *, stale_after_seconds: int, limit: int, session: AsyncSession | None = None
) -> list[GoalContinuationData]:
    db = await get_database()
    async with write_scope(db, session) as session:
        now = await database_clock.utc_now(session)
        legacy_cutoff = now - timedelta(seconds=stale_after_seconds)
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
                """  # noqa: S608  # QRY-5[module-constant]: _active_status_sql() renders the GOAL_ACTIVE_STATUSES constant
            ),
            {"now": now, "legacy_cutoff": legacy_cutoff, "limit": limit},
        )
        rows = result.mappings().all()
    return [GoalStore.continuation_from_row(row) for row in rows]


async def list_overdue_goal_ids(*, limit: int, session: AsyncSession | None = None) -> list[str]:
    """Find active goals whose deadline passed without a later goal update."""
    if limit <= 0:
        return []
    db = await get_database()
    async with write_scope(db, session) as session:
        now = await database_clock.utc_now(session)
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
                """  # noqa: S608  # QRY-5[module-constant]: _active_status_sql() renders the GOAL_ACTIVE_STATUSES constant
            ),
            {"now": now, "limit": limit},
        )
        rows = result.mappings().all()
    return [str(row["id"]) for row in rows]


async def list_waiting_goals_without_active_continuations(
    *,
    attention_nudge_after_seconds: int,
    limit: int,
    session: AsyncSession | None = None,
) -> list[str]:
    """Find user-attention waits due for a nudge. Artifact waits are intentionally excluded for now."""
    if limit <= 0:
        return []
    db = await get_database()
    async with write_scope(db, session) as session:
        cutoff = await database_clock.utc_now(session) - timedelta(seconds=attention_nudge_after_seconds)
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
                  AND NOT EXISTS (
                    SELECT 1
                    FROM conversation_markers m
                    WHERE m.source_type = :marker_source_type
                      AND m.source_id = g.id
                      AND m.state = 'active'
                  )
                ORDER BY g.updated_at ASC
                LIMIT :limit
                """
            ),
            {
                "cutoff": cutoff,
                "limit": limit,
                "marker_source_type": GOAL_MARKER_SOURCE_TYPE,
            },
        )
        rows = result.mappings().all()
    return [str(row["id"]) for row in rows]


async def list_attention_reminder_goal_ids(
    *,
    attention_reminder_after_seconds: int,
    limit: int,
    session: AsyncSession | None = None,
) -> list[str]:
    if limit <= 0:
        return []
    db = await get_database()
    async with write_scope(db, session) as session:
        cutoff = await database_clock.utc_now(session) - timedelta(seconds=attention_reminder_after_seconds)
        result = await session.execute(
            sa.text(
                f"""
                SELECT g.id
                FROM goal_runs g
                JOIN conversation_markers m
                  ON m.source_type = :marker_source_type
                 AND m.source_id = g.id
                 AND m.state = 'active'
                WHERE g.status = 'waiting'
                  AND g.archived_at IS NULL
                  AND m.created_at <= :cutoff
                  AND COALESCE(
                        (g.extra_metadata->'{ATTENTION_REMINDERS_METADATA_KEY}'->>'count')::integer, 0
                      ) < :max_reminders
                  AND COALESCE(
                        CASE WHEN substring(
                            g.extra_metadata->'{ATTENTION_REMINDERS_METADATA_KEY}'->>'last_sent_at' from 11
                        ) ~ '[+-]|[zZ]$'
                        THEN (g.extra_metadata->'{ATTENTION_REMINDERS_METADATA_KEY}'->>'last_sent_at')::timestamptz
                        ELSE (g.extra_metadata->'{ATTENTION_REMINDERS_METADATA_KEY}'->>'last_sent_at')::timestamp
                             AT TIME ZONE 'UTC' END,
                        m.created_at
                      ) <= :cutoff
                ORDER BY m.created_at ASC
                LIMIT :limit
                """  # noqa: S608  # QRY-5[module-constant]: ATTENTION_REMINDERS_METADATA_KEY is an imported module constant; cutoff/limits bound
            ),
            {
                "cutoff": cutoff,
                "limit": limit,
                "marker_source_type": GOAL_MARKER_SOURCE_TYPE,
                "max_reminders": _MAX_ATTENTION_REMINDERS,
            },
        )
        rows = result.mappings().all()
    return [str(row["id"]) for row in rows]


async def _record_attention_reminder(
    goal_id: str,
    *,
    attention_reminder_after_seconds: int,
) -> None:
    now = await database_clock.utc_now()
    snapshot = await GoalService.get_goal(goal_id)
    if snapshot is None or snapshot.goal.status != "waiting" or snapshot.goal.archived_at is not None:
        return
    marker = visible_goal_attention_marker(
        await ConversationService.get_marker(goal_attention_marker_id(goal_id)),
        conversation_id=snapshot.goal.conversation_id,
        goal_id=goal_id,
    )
    if marker is None:
        return

    cutoff = now - timedelta(seconds=attention_reminder_after_seconds)
    if marker.created_at > cutoff:
        return
    state = _attention_reminder_state(snapshot)
    if state is not None and (state.count >= _MAX_ATTENTION_REMINDERS or state.last_sent_at > cutoff):
        return

    reminder_index = 1 if state is None else state.count + 1
    original_status_message = snapshot.goal.current_status_message if state is None else state.original_status_message
    if original_status_message is None:
        raise GoalServiceError(f"Goal {goal_id} has attention without a status message")
    age_days = (now - marker.created_at).days
    reminder_state = {
        "count": reminder_index,
        "last_sent_at": now.isoformat(),
        "original_status_message": original_status_message,
    }
    await GoalService.record_checkpoint(
        goal_id,
        GoalCheckpoint(
            expected_version=snapshot.goal.version,
            outcome="ask_user",
            actor_type="system",
            actor_id=ATTENTION_REMINDER_ACTOR_ID,
            status_message=f"Still waiting on you ({age_days} days): {original_status_message}",
            attention_marker_kind=marker.kind,
            metadata={ATTENTION_REMINDERS_METADATA_KEY: reminder_state},
            idempotency_key=f"{ATTENTION_REMINDER_ACTOR_ID}:{goal_id}:{marker.created_at.isoformat()}:{reminder_index}",
        ),
        expected_attention_episode_started_at=marker.created_at,
    )
    logger.info(
        "Refreshed goal attention reminder",
        event="goal_attention_reminder",
        data={
            "goal_id": goal_id,
            "kind": marker.kind,
            "reminder_index": reminder_index,
        },
    )


def _attention_reminder_state(snapshot: GoalSnapshot) -> _AttentionReminderState | None:
    raw = snapshot.goal.extra_metadata.get(ATTENTION_REMINDERS_METADATA_KEY)
    if raw is None:
        return None
    expected_keys = {"count", "last_sent_at", "original_status_message"}
    if not isinstance(raw, dict) or set(raw) != expected_keys:
        raise GoalServiceError(f"Goal {snapshot.goal.id} has invalid attention reminder state")
    count = raw["count"]
    last_sent_at = raw["last_sent_at"]
    original_status_message = raw["original_status_message"]
    if (
        not isinstance(count, int)
        or isinstance(count, bool)
        or count < 1
        or count > _MAX_ATTENTION_REMINDERS
        or not isinstance(last_sent_at, str)
        or not isinstance(original_status_message, str)
        or not original_status_message
    ):
        raise GoalServiceError(f"Goal {snapshot.goal.id} has invalid attention reminder state")
    try:
        parsed_last_sent_at = datetime.fromisoformat(last_sent_at)
    except ValueError as exc:
        raise GoalServiceError(f"Goal {snapshot.goal.id} has invalid attention reminder state") from exc
    return _AttentionReminderState(
        count=count,
        last_sent_at=as_utc_aware(parsed_last_sent_at),
        original_status_message=original_status_message,
    )


def _active_status_sql() -> str:
    return "(" + ", ".join(f"'{status}'" for status in sorted(GOAL_ACTIVE_STATUSES)) + ")"


__all__ = [
    "GoalContinuationReconciliationResult",
    "list_attention_reminder_goal_ids",
    "list_overdue_goal_ids",
    "list_stale_active_continuations",
    "list_waiting_goals_without_active_continuations",
    "reconcile_stale_goal_continuations",
]
