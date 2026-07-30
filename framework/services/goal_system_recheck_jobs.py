"""Durable delayed jobs for system-created goal rechecks."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib

from framework.batch.job_store import JobMetadata, create_job
from framework.database.connection import get_current_tenant

GOAL_SYSTEM_RECHECK_OPERATION = "goal_system_recheck"


def goal_system_recheck_job_id(goal_id: str, root_call_id: str) -> str:
    digest = hashlib.sha256(f"{goal_id}:{root_call_id}".encode()).hexdigest()
    return f"goal_system_recheck_{digest[:32]}"


async def enqueue_goal_system_recheck(
    *,
    goal_id: str,
    conversation_id: str,
    continuation_id: str,
    root_call_id: str,
    user_id: str,
    run_after: datetime,
) -> str:
    if run_after.tzinfo is not None:
        raise ValueError("run_after must be UTC-naive")
    job_id = goal_system_recheck_job_id(goal_id, root_call_id)
    idempotency_key = f"goal_system_recheck:{goal_id}:{root_call_id}"
    payload = {
        "background_auth_mode": "internal_proxy",
        "conversation_id": conversation_id,
        "goal_id": goal_id,
        "continuation_id": continuation_id,
        "root_call_id": root_call_id,
        "idempotency_key": idempotency_key,
    }
    await create_job(
        job_id,
        user_id,
        [],
        JobMetadata(
            operation=GOAL_SYSTEM_RECHECK_OPERATION,
            config=payload,
            tenant_id=get_current_tenant(),
            idempotency_key=idempotency_key,
        ),
        run_after=run_after.replace(tzinfo=timezone.utc),
    )
    return job_id


__all__ = [
    "GOAL_SYSTEM_RECHECK_OPERATION",
    "enqueue_goal_system_recheck",
    "goal_system_recheck_job_id",
]
