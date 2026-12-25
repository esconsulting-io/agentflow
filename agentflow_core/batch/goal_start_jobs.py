"""Durable background jobs for goal-start follow-up."""

from __future__ import annotations

from typing import Any

from agentflow_core.batch.job_store import create_job
from agentflow_core.database.connection import get_current_tenant
from agentflow_core.execution.model_policy_snapshot import RuntimeModelPolicyOverlay
from agentflow_core.execution.runtime_scope_snapshot import capture_current_runtime_scope_snapshot
from agentflow_core.job_admission import JobMetadata
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins.budget_context import BudgetContext

GOAL_START_FOLLOW_UP_OPERATION = "goal_start_follow_up"
logger = get_logger()


def goal_start_follow_up_job_id(goal_id: str) -> str:
    return f"goal_start_{goal_id}"


async def enqueue_goal_start_follow_up(
    *,
    goal_id: str,
    conversation_id: str,
    conversation_run_id: str,
    root_call_id: str,
    user_id: str,
    model_policy_overlay: RuntimeModelPolicyOverlay | None,
    budget_context: BudgetContext,
) -> str:
    job_id = goal_start_follow_up_job_id(goal_id)
    request_payload: dict[str, Any] = {
        "background_auth_mode": "internal_proxy",
        "conversation_id": conversation_id,
        "goal_id": goal_id,
        "conversation_run_id": conversation_run_id,
        "root_call_id": root_call_id,
    }
    metadata = JobMetadata(
        operation=GOAL_START_FOLLOW_UP_OPERATION,
        config=request_payload,
        budget_context=budget_context.model_dump(mode="json", by_alias=True),
        idempotency_key=f"{GOAL_START_FOLLOW_UP_OPERATION}:{goal_id}",
        model_policy_overlay=model_policy_overlay,
        runtime_scope_snapshot=capture_current_runtime_scope_snapshot(),
    )
    existing = await create_job(job_id, user_id, [], metadata, retry_failed=True)
    if existing is not None:
        return job_id
    logger.info(
        "Goal start follow-up job enqueued",
        event="goal_start_follow_up_job_enqueued",
        data={
            "job_id": job_id,
            "conversation_id": conversation_id,
            "goal_id": goal_id,
            "tenant_id": get_current_tenant(),
            "user_id": user_id,
        },
    )
    return job_id


__all__ = ["GOAL_START_FOLLOW_UP_OPERATION", "enqueue_goal_start_follow_up", "goal_start_follow_up_job_id"]
