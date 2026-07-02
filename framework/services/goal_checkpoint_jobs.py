"""Durable jobs for post-run goal checkpointing."""

from __future__ import annotations

import hashlib
from typing import Any

from framework.batch.job_store import JobMetadata, create_job
from framework.database.connection import get_current_tenant
from framework.logging.enhanced_logger import get_logger

GOAL_CHECKPOINT_AFTER_RUN_OPERATION = "goal_checkpoint_after_run"
logger = get_logger()


def goal_checkpoint_after_run_job_id(*, goal_id: str, root_call_id: str) -> str:
    digest = hashlib.sha256(f"{goal_id}|{root_call_id}".encode()).hexdigest()
    return f"goal_checkpoint_{digest[:32]}"


async def enqueue_goal_checkpoint_after_run(
    *,
    conversation_id: str,
    root_call_id: str,
    goal_id: str,
    expected_goal_version: int,
    user_id: str,
) -> str:
    job_id = goal_checkpoint_after_run_job_id(goal_id=goal_id, root_call_id=root_call_id)
    request_payload: dict[str, Any] = {
        "background_auth_mode": "internal_proxy",
        "conversation_id": conversation_id,
        "root_call_id": root_call_id,
        "goal_id": goal_id,
        "expected_goal_version": expected_goal_version,
    }
    metadata = JobMetadata(
        operation=GOAL_CHECKPOINT_AFTER_RUN_OPERATION,
        config=request_payload,
        tenant_id=get_current_tenant(),
        idempotency_key=f"{GOAL_CHECKPOINT_AFTER_RUN_OPERATION}:{goal_id}:{root_call_id}",
    )
    await create_job(job_id, user_id, [], metadata)
    logger.info(
        "Goal checkpoint job enqueued",
        event="goal_checkpoint_after_run_job_enqueued",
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
    "GOAL_CHECKPOINT_AFTER_RUN_OPERATION",
    "enqueue_goal_checkpoint_after_run",
    "goal_checkpoint_after_run_job_id",
]
