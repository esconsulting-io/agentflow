"""Durable background jobs for goal progress reassessment."""

from __future__ import annotations

import hashlib
from typing import Any

from framework.batch.job_store import JobMetadata, create_job
from framework.database.connection import get_current_tenant
from framework.evals.context import active_eval_environment
from framework.execution.runtime_budget_snapshot import capture_current_runtime_budget_context_payload
from framework.execution.runtime_scope_snapshot import capture_current_runtime_scope_snapshot
from framework.execution.scoped_runtime import capture_current_runtime_model_policy_overlay
from framework.goals.models import GoalSnapshot
from framework.logging.enhanced_logger import get_logger

GOAL_PROGRESS_FOLLOW_UP_OPERATION = "goal_progress_follow_up"
logger = get_logger()


def goal_progress_follow_up_job_id(*, goal_id: str, version: int, reason_key: str) -> str:
    digest = hashlib.sha256(f"{goal_id}|{version}|{reason_key}".encode()).hexdigest()
    return f"goal_progress_{digest[:32]}"


async def enqueue_goal_progress_follow_up(
    *,
    snapshot: GoalSnapshot,
    reason_key: str,
    run_user_id: str,
    wake_reason: str | None = None,
    wake_payload: dict[str, Any] | None = None,
) -> str:
    if not run_user_id:
        raise ValueError("Goal progress follow-up requires a run user.")
    if (wake_reason is None) != (wake_payload is None):
        raise ValueError("wake_reason and wake_payload must be provided together")

    job_id = goal_progress_follow_up_job_id(
        goal_id=snapshot.goal.id,
        version=snapshot.goal.version,
        reason_key=reason_key,
    )
    request_payload: dict[str, Any] = {
        "background_auth_mode": "internal_proxy",
        "conversation_id": snapshot.goal.conversation_id,
        "goal_id": snapshot.goal.id,
        "goal_version": snapshot.goal.version,
        "reason_key": reason_key,
    }
    eval_environment = active_eval_environment()
    if eval_environment is not None:
        request_payload["eval_environment"] = eval_environment
    if wake_reason is not None:
        request_payload["wake_reason"] = str(wake_reason)
        request_payload["wake_payload"] = wake_payload
    metadata = JobMetadata(
        operation=GOAL_PROGRESS_FOLLOW_UP_OPERATION,
        config=request_payload,
        tenant_id=get_current_tenant(),
        budget_context=capture_current_runtime_budget_context_payload(),
        idempotency_key=(
            f"{GOAL_PROGRESS_FOLLOW_UP_OPERATION}:{snapshot.goal.id}:{snapshot.goal.version}:{reason_key}"
        ),
        model_policy_overlay=capture_current_runtime_model_policy_overlay(),
        runtime_scope_snapshot=capture_current_runtime_scope_snapshot(),
    )
    await create_job(job_id, run_user_id, [], metadata)
    logger.info(
        "Goal progress follow-up job enqueued",
        event="goal_progress_follow_up_job_enqueued",
        data={
            "job_id": job_id,
            "conversation_id": snapshot.goal.conversation_id,
            "goal_id": snapshot.goal.id,
            "goal_version": snapshot.goal.version,
            "reason_key": reason_key,
            "tenant_id": metadata.tenant_id,
            "user_id": run_user_id,
        },
    )
    return job_id


__all__ = [
    "GOAL_PROGRESS_FOLLOW_UP_OPERATION",
    "enqueue_goal_progress_follow_up",
    "goal_progress_follow_up_job_id",
]
