"""Durable background jobs for goal continuation follow-up."""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING, Any

from agentflow_core.batch.job_store import create_job
from agentflow_core.database.connection import get_current_tenant
from agentflow_core.execution.runtime_budget_snapshot import capture_current_runtime_budget_context_payload
from agentflow_core.execution.runtime_scope_snapshot import capture_current_runtime_scope_snapshot
from agentflow_core.execution.scoped_runtime import capture_current_runtime_model_policy_overlay
from agentflow_core.job_admission import JobMetadata
from agentflow_core.observability.enhanced_logger import get_logger

if TYPE_CHECKING:
    from agentflow_core.goals.service_support import GoalContinuationRequestRecord

GOAL_CONTINUATION_FOLLOW_UP_OPERATION = "goal_continuation_follow_up"
logger = get_logger()


def goal_continuation_follow_up_job_id(*, continuation_id: str, idempotency_key: str) -> str:
    # Replays reuse the deterministic job. A failed existing job is reset to queued by enqueue.
    digest = hashlib.sha256(f"{continuation_id}|{idempotency_key}".encode()).hexdigest()
    return f"goal_continuation_{digest[:32]}"


async def enqueue_goal_continuation_follow_up(
    record: GoalContinuationRequestRecord,
    *,
    session: Any | None = None,
    user_id: str,
) -> str:
    job_id = goal_continuation_follow_up_job_id(
        continuation_id=record.continuation_id,
        idempotency_key=record.idempotency_key,
    )
    request_payload = {
        "background_auth_mode": "internal_proxy",
        "conversation_id": record.snapshot.goal.conversation_id,
        "continuation_id": record.continuation_id,
        "goal_id": record.snapshot.goal.id,
        "idempotency_key": record.idempotency_key,
    }
    items = [
        {
            "continuation_id": record.continuation_id,
            "idempotency_key": record.idempotency_key,
        }
    ]
    metadata = JobMetadata(
        operation=GOAL_CONTINUATION_FOLLOW_UP_OPERATION,
        config=request_payload,
        budget_context=capture_current_runtime_budget_context_payload(),
        idempotency_key=f"{GOAL_CONTINUATION_FOLLOW_UP_OPERATION}:{record.continuation_id}:{record.idempotency_key}",
        model_policy_overlay=capture_current_runtime_model_policy_overlay(),
        runtime_scope_snapshot=capture_current_runtime_scope_snapshot(),
    )
    existing = await create_job(
        job_id=job_id, user_id=user_id, items=items, metadata=metadata, retry_failed=True, session=session
    )
    if existing is not None:
        return job_id
    logger.info(
        "Goal continuation follow-up job enqueued",
        event="goal_continuation_follow_up_job_enqueued",
        data={
            "job_id": job_id,
            "conversation_id": record.snapshot.goal.conversation_id,
            "continuation_id": record.continuation_id,
            "goal_id": record.snapshot.goal.id,
            "idempotency_key": record.idempotency_key,
            "tenant_id": get_current_tenant(),
            "user_id": user_id,
        },
    )
    return job_id
