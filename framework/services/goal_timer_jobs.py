"""Durable delayed jobs for goal wait branches."""

from __future__ import annotations

from datetime import datetime
import hashlib
from typing import Any

from framework.batch.job_store import JobMetadata, create_job, create_job_in_session
from framework.database.connection import get_current_tenant
from framework.execution.runtime_budget_snapshot import capture_current_runtime_budget_context_payload
from framework.execution.runtime_scope_snapshot import capture_current_runtime_scope_snapshot
from framework.execution.scoped_runtime import capture_current_runtime_model_policy_overlay
from framework.goals.models import GoalContinuationData
from framework.json_types import JsonObject
from framework.utils.datetime_utils import as_utc_aware

GOAL_TIMER_OPERATION = "goal_timer"


def goal_timer_idempotency_key(continuation_id: str, branch_id: str) -> str:
    return f"goal_timer:{continuation_id}:{branch_id}"


def goal_timer_job_id(continuation_id: str, branch_id: str) -> str:
    digest = hashlib.sha256(goal_timer_idempotency_key(continuation_id, branch_id).encode()).hexdigest()
    return f"goal_timer_{digest[:32]}"


async def enqueue_goal_timer(
    *,
    goal_id: str,
    conversation_id: str,
    continuation_id: str,
    branch_id: str,
    reason: str,
    payload: JsonObject,
    user_id: str,
    run_after: datetime,
    session: Any | None = None,
) -> str:
    if reason not in {"timer_fired", "system_recheck"}:
        raise ValueError("Goal timers support only timer_fired and system_recheck wakes")
    job_id = goal_timer_job_id(continuation_id, branch_id)
    idempotency_key = goal_timer_idempotency_key(continuation_id, branch_id)
    request_payload = {
        "background_auth_mode": "internal_proxy",
        "conversation_id": conversation_id,
        "goal_id": goal_id,
        "continuation_id": continuation_id,
        "branch_id": branch_id,
        "wake_reason": reason,
        "wake_payload": payload,
    }
    metadata = JobMetadata(
        operation=GOAL_TIMER_OPERATION,
        config=request_payload,
        tenant_id=get_current_tenant(),
        budget_context=capture_current_runtime_budget_context_payload(),
        idempotency_key=idempotency_key,
        model_policy_overlay=capture_current_runtime_model_policy_overlay(),
        runtime_scope_snapshot=capture_current_runtime_scope_snapshot(),
    )
    run_after_utc = as_utc_aware(run_after)
    if session is None:
        await create_job(job_id, user_id, [], metadata, run_after=run_after_utc, retry_failed=True)
    else:
        await create_job_in_session(
            session,
            job_id=job_id,
            user_id=user_id,
            items=[],
            metadata=metadata,
            run_after=run_after_utc,
            retry_failed=True,
        )
    return job_id


def timed_branch_ids(continuation: GoalContinuationData) -> list[str]:
    signature = continuation.extra_metadata.get("waitSignature")
    config = signature.get("config") if isinstance(signature, dict) else None
    if not isinstance(config, dict):
        return ["system_recheck"] if continuation.wait_kind == "system_recheck" else []
    return [branch_id for branch_id, _config in timed_branch_configs(config)]


def timed_branch_configs(config: JsonObject) -> list[tuple[str, JsonObject]]:
    if "durationMs" in config:
        return [("delay", config)]
    branches = config.get("branches")
    if isinstance(branches, list):
        timed: list[tuple[str, dict[str, Any]]] = []
        for branch in branches:
            if not isinstance(branch, dict):
                raise ValueError("waitSignature.config.branches entries must be JSON objects")
            if branch.get("waitType") not in {"timer", "date"}:
                continue
            branch_id = branch.get("id")
            if not isinstance(branch_id, str) or not branch_id or branch_id != branch_id.strip():
                raise ValueError("Timed wait branches require a non-empty exact id")
            timed.append((branch_id, branch))
        return timed
    if config.get("waitType") in {"timer", "date"}:
        return [("matched", config)]
    return []


__all__ = [
    "GOAL_TIMER_OPERATION",
    "enqueue_goal_timer",
    "goal_timer_idempotency_key",
    "goal_timer_job_id",
    "timed_branch_configs",
    "timed_branch_ids",
]
