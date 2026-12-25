"""Durable background jobs for goal progress reassessment."""

from __future__ import annotations

import hashlib
from typing import Any

from agentflow_core.batch.job_store import create_job
from agentflow_core.batch.payloads import GoalProgressPayload
from agentflow_core.database.connection import get_current_tenant
from agentflow_core.evals.context import active_eval_environment
from agentflow_core.execution.runtime_budget_snapshot import capture_current_runtime_budget_context_payload
from agentflow_core.execution.runtime_scope_snapshot import capture_current_runtime_scope_snapshot
from agentflow_core.execution.scoped_runtime import capture_current_runtime_model_policy_overlay
from agentflow_core.goals.models import GoalSnapshot
from agentflow_core.job_admission import JobMetadata
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.utils.json_types import JsonObject

GOAL_PROGRESS_FOLLOW_UP_OPERATION = "goal_progress_follow_up"
logger = get_logger()


def goal_progress_follow_up_call_id(goal_id: str, version: int, *, reason_key: str | None = None) -> str:
    digest = hashlib.sha256(_goal_progress_follow_up_id_source(goal_id, version, reason_key).encode()).hexdigest()
    return f"goal_progress_{digest[:32]}"


def goal_progress_follow_up_part_id(goal_id: str, version: int, *, reason_key: str | None = None) -> str:
    digest = hashlib.sha256(_goal_progress_follow_up_id_source(goal_id, version, reason_key).encode()).hexdigest()
    return f"msg_goalprogress_{digest[:32]}"


def _goal_progress_follow_up_id_source(goal_id: str, version: int, reason_key: str | None) -> str:
    if reason_key is None:
        return f"{goal_id}:{version}"
    return f"{goal_id}:{version}:{reason_key}"


def goal_progress_follow_up_job_id(*, goal_id: str, version: int, reason_key: str) -> str:
    digest = hashlib.sha256(f"{goal_id}|{version}|{reason_key}".encode()).hexdigest()
    return f"goal_progress_{digest[:32]}"


async def enqueue_goal_progress_follow_up(
    *,
    snapshot: GoalSnapshot,
    reason_key: str,
    run_user_id: str,
    wake_reason: str | None = None,
    wake_payload: JsonObject | None = None,
) -> str:
    if not run_user_id:
        raise ValueError("Goal progress follow-up requires a run user.")
    payload = GoalProgressPayload(
        goal_id=snapshot.goal.id,
        goal_version=snapshot.goal.version,
        reason_key=reason_key,
        eval_environment=active_eval_environment(),
        wake_reason=wake_reason,
        wake_payload=wake_payload,
    )

    job_id = goal_progress_follow_up_job_id(
        goal_id=snapshot.goal.id,
        version=snapshot.goal.version,
        reason_key=reason_key,
    )
    request_payload: dict[str, Any] = {
        "background_auth_mode": "internal_proxy",
        "conversation_id": snapshot.goal.conversation_id,
        **payload.model_dump(mode="json", exclude_none=True),
    }
    metadata = JobMetadata(
        operation=GOAL_PROGRESS_FOLLOW_UP_OPERATION,
        config=request_payload,
        budget_context=capture_current_runtime_budget_context_payload(),
        idempotency_key=(
            f"{GOAL_PROGRESS_FOLLOW_UP_OPERATION}:{snapshot.goal.id}:{snapshot.goal.version}:{reason_key}"
        ),
        model_policy_overlay=capture_current_runtime_model_policy_overlay(),
        runtime_scope_snapshot=capture_current_runtime_scope_snapshot(),
    )
    existing = await create_job(job_id, run_user_id, [], metadata, retry_failed=True)
    if existing is not None:
        return job_id
    logger.info(
        "Goal progress follow-up job enqueued",
        event="goal_progress_follow_up_job_enqueued",
        data={
            "job_id": job_id,
            "conversation_id": snapshot.goal.conversation_id,
            "goal_id": snapshot.goal.id,
            "goal_version": snapshot.goal.version,
            "reason_key": reason_key,
            "tenant_id": get_current_tenant(),
            "user_id": run_user_id,
        },
    )
    return job_id


__all__ = [
    "GOAL_PROGRESS_FOLLOW_UP_OPERATION",
    "enqueue_goal_progress_follow_up",
    "goal_progress_follow_up_job_id",
]
