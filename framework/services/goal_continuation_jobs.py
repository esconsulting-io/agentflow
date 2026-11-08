"""Durable background jobs for goal continuation follow-up."""

from __future__ import annotations

import hashlib
from typing import Any

from framework.batch.job_store import (
    JobMetadata,
    create_job,
    create_job_in_session,
    reset_failed_job_to_queued,
    reset_failed_job_to_queued_in_session,
)
from framework.database.connection import get_current_tenant
from framework.execution.runtime_budget_snapshot import capture_current_runtime_budget_context_payload
from framework.execution.runtime_scope_snapshot import capture_current_runtime_scope_snapshot
from framework.execution.scoped_runtime import capture_current_runtime_model_policy_overlay
from framework.logging.enhanced_logger import get_logger
from framework.services.goal_service import GoalContinuationRequestRecord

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
        tenant_id=get_current_tenant(),
        budget_context=capture_current_runtime_budget_context_payload(),
        idempotency_key=f"{GOAL_CONTINUATION_FOLLOW_UP_OPERATION}:{record.continuation_id}:{record.idempotency_key}",
        model_policy_overlay=capture_current_runtime_model_policy_overlay(),
        runtime_scope_snapshot=capture_current_runtime_scope_snapshot(),
    )
    if session is not None:
        existing = await create_job_in_session(
            session,
            job_id=job_id,
            user_id=user_id,
            items=items,
            metadata=metadata,
        )
        if existing is not None and existing.get("status") == "failed":
            await reset_failed_job_to_queued_in_session(
                session,
                job_id=job_id,
                user_id=user_id,
                items=items,
                metadata=metadata,
            )
    else:
        existing = await create_job(
            job_id=job_id,
            user_id=user_id,
            items=items,
            metadata=metadata,
        )
        if existing is not None and existing.get("status") == "failed":
            await reset_failed_job_to_queued(
                job_id=job_id,
                user_id=user_id,
                items=items,
                metadata=metadata,
            )
    logger.info(
        "Goal continuation follow-up job enqueued",
        event="goal_continuation_follow_up_job_enqueued",
        data={
            "job_id": job_id,
            "conversation_id": record.snapshot.goal.conversation_id,
            "continuation_id": record.continuation_id,
            "goal_id": record.snapshot.goal.id,
            "idempotency_key": record.idempotency_key,
            "tenant_id": metadata.tenant_id,
            "user_id": user_id,
        },
    )
    return job_id
