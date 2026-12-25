"""Durable user-requested goal reassessment jobs."""

from __future__ import annotations

from agentflow_core.agents.goal_background_run_guard import ensure_goal_background_run_slot
from agentflow_core.batch.goal_progress_jobs import goal_progress_follow_up_call_id
from agentflow_core.batch.job_store import ASYNC_JOB_RUNNING_STATUSES, create_job
from agentflow_core.batch.payloads import GoalVersionPayload
from agentflow_core.database.connection import get_current_tenant
from agentflow_core.execution.model_policy_snapshot import RuntimeModelPolicyOverlay
from agentflow_core.execution.runtime_scope_snapshot import capture_current_runtime_scope_snapshot
from agentflow_core.goals.models import GoalSnapshot
from agentflow_core.job_admission import JobMetadata
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins.budget_context import BudgetContext

GOAL_CHECK_NOW_OPERATION = "goal_check_now"
GOAL_CHECK_NOW_REASON_KEY = "user_check_now"
USER_CHECK_NOW_SEED_NOTE = (
    "The user requested an immediate re-check. Reassess relevant outside-world state now, then act, "
    "re-arm the wait, or report what still blocks progress."
)
logger = get_logger()


class GoalCheckNowAlreadyQueuedError(RuntimeError):
    """Raised when the current goal version already has a reassessment job."""


def goal_check_now_job_id(goal_id: str, version: int) -> str:
    return f"goal_check_now_{goal_id}_{version}"


async def enqueue_goal_check_now(
    *,
    snapshot: GoalSnapshot,
    user_id: str,
    model_policy_overlay: RuntimeModelPolicyOverlay | None,
    budget_context: BudgetContext,
) -> str:
    goal = snapshot.goal
    payload = GoalVersionPayload(goal_id=goal.id, goal_version=goal.version)
    root_call_id = goal_progress_follow_up_call_id(
        goal.id,
        goal.version,
        reason_key=GOAL_CHECK_NOW_REASON_KEY,
    )
    await ensure_goal_background_run_slot(
        conversation_id=goal.conversation_id,
        root_call_id=root_call_id,
    )

    job_id = goal_check_now_job_id(goal.id, goal.version)
    request_payload = {
        "background_auth_mode": "internal_proxy",
        "conversation_id": goal.conversation_id,
        **payload.model_dump(mode="json"),
    }
    metadata = JobMetadata(
        operation=GOAL_CHECK_NOW_OPERATION,
        config=request_payload,
        budget_context=budget_context.model_dump(mode="json", by_alias=True),
        idempotency_key=f"{GOAL_CHECK_NOW_OPERATION}:{goal.id}:{goal.version}",
        model_policy_overlay=model_policy_overlay,
        runtime_scope_snapshot=capture_current_runtime_scope_snapshot(),
    )
    existing = await create_job(job_id, user_id, [], metadata, retry_failed=True)
    if existing is not None:
        if existing.get("status") in ASYNC_JOB_RUNNING_STATUSES:
            raise GoalCheckNowAlreadyQueuedError("A re-check is already queued or running for this goal.")
        raise GoalCheckNowAlreadyQueuedError("A re-check already exists for this goal version.")

    logger.info(
        "Goal check-now job enqueued",
        event="goal_check_now_job_enqueued",
        data={
            "job_id": job_id,
            "conversation_id": goal.conversation_id,
            "goal_id": goal.id,
            "goal_version": goal.version,
            "tenant_id": get_current_tenant(),
            "user_id": user_id,
        },
    )
    return job_id


__all__ = [
    "GOAL_CHECK_NOW_OPERATION",
    "GOAL_CHECK_NOW_REASON_KEY",
    "USER_CHECK_NOW_SEED_NOTE",
    "GoalCheckNowAlreadyQueuedError",
    "enqueue_goal_check_now",
    "goal_check_now_job_id",
]
