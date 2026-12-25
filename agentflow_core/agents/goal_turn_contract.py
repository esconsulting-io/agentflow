"""Evaluate whether durable goal state owns the next turn."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING

from agentflow_core.batch.goal_timer_jobs import enqueue_goal_timer
from agentflow_core.config.settings import (
    GOAL_TIMED_CONTINUATION_STALE_GRACE_SECONDS,
    GOAL_UNDECLARED_TURN_DEFAULT_WAIT_SECONDS,
)
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database import clock as database_clock
from agentflow_core.database.connection import get_database
from agentflow_core.goal_runs.goal_service import GoalService
from agentflow_core.goals.conversation_markers import goal_attention_marker_id
from agentflow_core.goals.errors import GoalNotFoundError
from agentflow_core.goals.models import GoalCheckpoint, GoalContinuationCreate, GoalSnapshot
from agentflow_core.goals.wake_types import WakeReason
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.utils.db_session import write_scope

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from agentflow_core.goals.service_support import (
        GoalCheckpointMutation as _GoalCheckpointMutation,
        GoalContinuationMutation as _GoalContinuationMutation,
    )

logger = get_logger()

SYSTEM_RECHECK_SUMMARY = "System re-check: the previous turn ended without a declared next step."
SYSTEM_RECHECK_STATUS_MESSAGE = "No next step was declared, so I've scheduled a re-check."


@dataclass(frozen=True)
class DeclarationResult:
    declared: bool
    reason: str
    snapshot: GoalSnapshot


async def goal_turn_is_declared(goal_id: str) -> DeclarationResult:
    snapshot = await GoalService.get_goal(goal_id)
    if snapshot is None:
        raise GoalNotFoundError(f"Goal {goal_id} not found")

    status = snapshot.goal.status
    if status in {"paused", "completed", "cancelled", "blocked"}:
        return DeclarationResult(declared=True, reason=f"goal_status:{status}", snapshot=snapshot)

    if await GoalService.has_active_continuation(goal_id):
        return DeclarationResult(declared=True, reason="active_continuation", snapshot=snapshot)

    marker = await ConversationService.get_marker(goal_attention_marker_id(goal_id))
    if marker is not None and marker.state == "active":
        return DeclarationResult(declared=True, reason="attention_marker", snapshot=snapshot)

    artifact_wait = snapshot.goal.extra_metadata.get("waiting_on_artifact")
    if (
        status == "waiting"
        and isinstance(artifact_wait, dict)
        and isinstance(artifact_wait.get("artifact_id"), str)
        and isinstance(artifact_wait.get("artifact_type"), str)
        and isinstance(artifact_wait.get("summary"), str)
    ):
        return DeclarationResult(declared=True, reason="artifact_wait", snapshot=snapshot)

    return DeclarationResult(declared=False, reason="undeclared", snapshot=snapshot)


async def enforce_goal_turn_contract(goal_id: str, root_call_id: str) -> GoalSnapshot:
    declaration = await goal_turn_is_declared(goal_id)
    snapshot = declaration.snapshot
    if declaration.declared:
        return snapshot
    created, mutation, checkpoint = await _schedule_system_recheck(snapshot, root_call_id)
    continuation = created.continuation
    await GoalService._publish_continuation_creation(created)
    await GoalService._publish_goal_checkpoint(mutation, checkpoint)
    logger.info(
        "Scheduled a recheck for a goal without a declared next step",
        event="goal_turn_undeclared",
        data={
            "goal_id": goal_id,
            "root_call_id": root_call_id,
            "recheck_at": continuation.expected_fire_at.isoformat() if continuation.expected_fire_at else None,
        },
    )
    return mutation.snapshot


async def _schedule_system_recheck(
    snapshot: GoalSnapshot, root_call_id: str, *, session: AsyncSession | None = None
) -> tuple[_GoalContinuationMutation, _GoalCheckpointMutation, GoalCheckpoint]:
    """Write the recheck wait in one transaction (the caller's when joined); the caller publishes after the commit."""
    goal_id = snapshot.goal.id
    owner_user_id = snapshot.goal.created_by_user_id
    if owner_user_id is None:
        raise ValueError("System goal rechecks require a goal owner")
    db = await get_database()
    idempotency_key = f"goal_system_recheck:{goal_id}:{root_call_id}"
    async with write_scope(db, session) as session:
        now = await database_clock.utc_now(session)
        recheck_at = now + timedelta(seconds=GOAL_UNDECLARED_TURN_DEFAULT_WAIT_SECONDS)
        created = await GoalService._create_continuation_in_session(
            session,
            GoalContinuationCreate(
                goal_id=goal_id,
                summary=SYSTEM_RECHECK_SUMMARY,
                actor_type="system",
                actor_id="turn_contract",
                wait_kind="system_recheck",
                expected_fire_at=recheck_at,
                health_check_at=recheck_at + timedelta(seconds=GOAL_TIMED_CONTINUATION_STALE_GRACE_SECONDS),
                idempotency_key=idempotency_key,
                metadata={"root_call_id": root_call_id},
            ),
        )
        continuation = created.continuation
        if continuation.expected_fire_at is None:
            raise ValueError("System goal recheck requires a persisted deadline")
        await enqueue_goal_timer(
            goal_id=goal_id,
            conversation_id=snapshot.goal.conversation_id,
            continuation_id=continuation.id,
            branch_id="system_recheck",
            reason=WakeReason.SYSTEM_RECHECK.value,
            payload={"purpose": SYSTEM_RECHECK_SUMMARY, "root_call_id": root_call_id},
            user_id=owner_user_id,
            run_after=continuation.expected_fire_at,
            session=session,
        )
        checkpoint = GoalCheckpoint(
            expected_version=snapshot.goal.version,
            outcome="wait",
            actor_type="system",
            actor_id="turn_contract",
            summary=SYSTEM_RECHECK_SUMMARY,
            status_message=SYSTEM_RECHECK_STATUS_MESSAGE,
            expected_fire_at=continuation.expected_fire_at,
            idempotency_key=f"{idempotency_key}:checkpoint",
            metadata={"continuation_id": continuation.id},
        )
        mutation = await GoalService._record_checkpoint_in_session(session, goal_id, checkpoint)
    return created, mutation, checkpoint


__all__ = [
    "DeclarationResult",
    "SYSTEM_RECHECK_STATUS_MESSAGE",
    "SYSTEM_RECHECK_SUMMARY",
    "enforce_goal_turn_contract",
    "goal_turn_is_declared",
]
