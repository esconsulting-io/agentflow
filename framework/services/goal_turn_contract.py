"""Evaluate whether durable goal state owns the next turn."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from config.settings import GOAL_TIMED_CONTINUATION_STALE_GRACE_SECONDS, GOAL_UNDECLARED_TURN_DEFAULT_WAIT_SECONDS
from framework.batch.job_store import mark_cancelled
from framework.goals.conversation_markers import goal_attention_marker_id
from framework.goals.models import GoalCheckpoint, GoalContinuationCreate, GoalSnapshot
from framework.logging.enhanced_logger import get_logger
from framework.services.conversation_service import ConversationService
from framework.services.goal_service import GoalNotFoundError, GoalService
from framework.services.goal_timer_jobs import enqueue_goal_timer
from framework.services.goal_wake import WakeReason
from framework.utils.datetime_utils import utc_now_naive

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

    continuations = await GoalService.list_continuations(goal_id, limit=100)
    if any(continuation.status == "active" for continuation in continuations):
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
    if snapshot.goal.created_by_user_id is None:
        raise ValueError("System goal rechecks require a goal owner")

    recheck_at = utc_now_naive() + timedelta(seconds=GOAL_UNDECLARED_TURN_DEFAULT_WAIT_SECONDS)
    idempotency_key = f"goal_system_recheck:{goal_id}:{root_call_id}"
    logger.info(
        "Goal turn ended without a declared next step",
        event="goal_turn_undeclared",
        data={"goal_id": goal_id, "root_call_id": root_call_id, "recheck_at": recheck_at.isoformat()},
    )
    continuation = await GoalService.create_continuation(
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
        )
    )
    job_id: str | None = None
    try:
        job_id = await enqueue_goal_timer(
            goal_id=goal_id,
            conversation_id=snapshot.goal.conversation_id,
            continuation_id=continuation.id,
            branch_id="system_recheck",
            reason=WakeReason.SYSTEM_RECHECK.value,
            payload={"purpose": SYSTEM_RECHECK_SUMMARY, "root_call_id": root_call_id},
            user_id=snapshot.goal.created_by_user_id,
            run_after=recheck_at,
        )
        checkpoint = await GoalService.record_checkpoint(
            goal_id,
            GoalCheckpoint(
                expected_version=snapshot.goal.version,
                outcome="wait",
                actor_type="system",
                actor_id="turn_contract",
                summary=SYSTEM_RECHECK_SUMMARY,
                status_message=SYSTEM_RECHECK_STATUS_MESSAGE,
                idempotency_key=f"{idempotency_key}:checkpoint",
                metadata={"continuation_id": continuation.id},
            ),
        )
    except Exception:
        try:
            if job_id is not None:
                await mark_cancelled(job_id, "Goal turn contract setup failed before checkpoint")
        finally:
            await GoalService.close_continuation(
                continuation.id,
                status="failed",
                actor_type="system",
                actor_id="turn_contract",
            )
        raise
    return checkpoint


__all__ = [
    "DeclarationResult",
    "SYSTEM_RECHECK_STATUS_MESSAGE",
    "SYSTEM_RECHECK_SUMMARY",
    "enforce_goal_turn_contract",
    "goal_turn_is_declared",
]
