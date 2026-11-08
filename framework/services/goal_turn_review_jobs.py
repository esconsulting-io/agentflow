"""Durable jobs for advisory goal-turn review."""

from __future__ import annotations

import hashlib
from typing import Any

from framework.batch.job_store import JobMetadata, create_job
from framework.database.connection import get_current_tenant
from framework.execution.runtime_budget_snapshot import capture_current_runtime_budget_context_payload
from framework.execution.runtime_scope_snapshot import capture_current_runtime_scope_snapshot
from framework.execution.scoped_runtime import capture_current_runtime_model_policy_overlay
from framework.logging.enhanced_logger import get_logger

GOAL_TURN_REVIEW_OPERATION = "goal_turn_review"
logger = get_logger()


def goal_turn_review_job_id(*, goal_id: str, root_call_id: str) -> str:
    digest = hashlib.sha256(f"{goal_id}|{root_call_id}".encode()).hexdigest()
    return f"goal_turn_review_{digest[:32]}"


async def enqueue_goal_turn_review(
    *,
    conversation_id: str,
    root_call_id: str,
    goal_id: str,
    expected_goal_version: int,
    user_id: str,
    agent_id: str | None = None,
) -> str:
    job_id = goal_turn_review_job_id(goal_id=goal_id, root_call_id=root_call_id)
    request_payload: dict[str, Any] = {
        "background_auth_mode": "internal_proxy",
        "conversation_id": conversation_id,
        "root_call_id": root_call_id,
        "goal_id": goal_id,
        "expected_goal_version": expected_goal_version,
    }
    if agent_id is not None:
        request_payload["agent_id"] = agent_id
    metadata = JobMetadata(
        operation=GOAL_TURN_REVIEW_OPERATION,
        config=request_payload,
        tenant_id=get_current_tenant(),
        budget_context=capture_current_runtime_budget_context_payload(),
        idempotency_key=f"{GOAL_TURN_REVIEW_OPERATION}:{goal_id}:{root_call_id}",
        model_policy_overlay=capture_current_runtime_model_policy_overlay(),
        runtime_scope_snapshot=capture_current_runtime_scope_snapshot(),
    )
    await create_job(job_id, user_id, [], metadata)
    logger.info(
        "Goal turn review job enqueued",
        event="goal_turn_review_job_enqueued",
        data={
            "job_id": job_id,
            "conversation_id": conversation_id,
            "goal_id": goal_id,
            "root_call_id": root_call_id,
            "tenant_id": metadata.tenant_id,
        },
    )
    return job_id


__all__ = [
    "GOAL_TURN_REVIEW_OPERATION",
    "enqueue_goal_turn_review",
    "goal_turn_review_job_id",
]
