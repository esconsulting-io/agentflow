"""Single entry point for durable goal wait and recovery wakes."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from typing import Any, Mapping

from agentflow_core.batch.goal_progress_jobs import enqueue_goal_progress_follow_up
from agentflow_core.batch.goal_timer_jobs import goal_timer_job_id
from agentflow_core.database.connection import get_current_tenant
from agentflow_core.goal_runs.goal_service import GoalService
from agentflow_core.goals.errors import GoalNotFoundError, GoalServiceError
from agentflow_core.goals.feature_policy import is_goal_feature_enabled
from agentflow_core.goals.models import GoalContinuationRequest, GoalSnapshot
from agentflow_core.goals.service_support import GoalContinuationRequestRecord
from agentflow_core.goals.wake_types import CONTINUATION_WAKE_REASONS, PROGRESS_WAKE_REASONS, WakeReason
from agentflow_core.utils.json_types import JsonObject


@dataclass(frozen=True, slots=True)
class WakeResult:
    snapshot: GoalSnapshot
    record: GoalContinuationRequestRecord | None = None
    job_id: str | None = None


async def wake_goal(
    goal_id: str,
    *,
    reason: WakeReason,
    payload: JsonObject,
    continuation_id: str | None = None,
    branch_id: str | None = None,
) -> WakeResult:
    if not isinstance(reason, WakeReason):
        raise GoalServiceError("reason must be a WakeReason")
    if not isinstance(payload, dict):
        raise GoalServiceError("payload must be a JSON object")
    if reason in CONTINUATION_WAKE_REASONS:
        if continuation_id is None:
            raise GoalServiceError(f"continuation_id is required for {reason.value}")
        return await _wake_continuation(
            goal_id=goal_id,
            continuation_id=continuation_id,
            branch_id=branch_id,
            reason=reason,
            payload=payload,
        )
    if reason in PROGRESS_WAKE_REASONS:
        if continuation_id is not None:
            raise GoalServiceError(f"continuation_id is forbidden for {reason.value}")
        if branch_id is not None:
            raise GoalServiceError(f"branch_id is forbidden for {reason.value}")
        return await _wake_progress(goal_id=goal_id, reason=reason, payload=payload)
    raise GoalServiceError(f"Unsupported wake reason {reason!r}")


async def _wake_continuation(
    *,
    goal_id: str,
    continuation_id: str,
    branch_id: str | None,
    reason: WakeReason,
    payload: dict[str, Any],
) -> WakeResult:
    if reason is WakeReason.TIMER_FIRED:
        if branch_id is None:
            raise GoalServiceError("branch_id is required for timer_fired")
        if payload.get("branch_id") != branch_id:
            raise GoalServiceError("timer_fired payload branch_id must match branch_id")
    elif branch_id is not None:
        raise GoalServiceError(f"branch_id is forbidden for {reason.value}")

    request = _continuation_request(
        continuation_id=continuation_id,
        branch_id=branch_id,
        reason=reason,
        payload=payload,
    )
    winning_timer_job_id = _wake_timer_job_id(reason, continuation_id, branch_id)
    record = await GoalService.record_continuation_request_and_enqueue_follow_up(
        continuation_id,
        request,
        feature_enabled=is_goal_feature_enabled(get_current_tenant()),
        goal_id=goal_id,
        winning_timer_job_id=winning_timer_job_id,
        wake_reason=reason,
    )
    return WakeResult(snapshot=record.snapshot, record=record)


async def _wake_progress(
    *,
    goal_id: str,
    reason: WakeReason,
    payload: dict[str, Any],
) -> WakeResult:
    snapshot = await GoalService.get_goal(goal_id)
    if snapshot is None:
        raise GoalNotFoundError(f"Goal {goal_id} not found")
    owner_user_id = snapshot.goal.created_by_user_id
    if owner_user_id is None:
        raise GoalServiceError("Goal wake requires a goal owner")
    serialized = json.dumps(payload, separators=(",", ":"), sort_keys=True)
    digest = hashlib.sha256(serialized.encode()).hexdigest()[:24]
    job_id = await enqueue_goal_progress_follow_up(
        snapshot=snapshot,
        reason_key=f"goal_wake:{reason.value}:{digest}",
        run_user_id=owner_user_id,
        wake_reason=reason,
        wake_payload=payload,
    )
    return WakeResult(snapshot=snapshot, job_id=job_id)


def _continuation_request(
    *,
    continuation_id: str,
    branch_id: str | None,
    reason: WakeReason,
    payload: dict[str, Any],
) -> GoalContinuationRequest:
    wake = {"reason": reason.value, "payload": payload}
    if reason is WakeReason.EVENT_FIRED:
        metadata = payload.get("metadata", {})
        if not isinstance(metadata, dict):
            raise GoalServiceError("event_fired payload metadata must be a JSON object")
        request_metadata = dict(metadata)
        request_metadata["wake"] = wake
        return GoalContinuationRequest(
            actor_type="workflow",
            actor_id=_optional_string(payload, "actor_id"),
            summary=_optional_string(payload, "summary"),
            source_event_id=_optional_string(payload, "source_event_id"),
            idempotency_key=_required_string(payload, "idempotency_key"),
            metadata=request_metadata,
        )

    actor_id = _wake_timer_job_id(reason, continuation_id, branch_id) or f"goal_wake:{reason.value}"
    summary = _internal_summary(reason, payload)
    idempotency_payload = json.dumps(payload, separators=(",", ":"), sort_keys=True)
    idempotency_digest = hashlib.sha256(idempotency_payload.encode()).hexdigest()[:32]
    return GoalContinuationRequest(
        actor_type="system",
        actor_id=actor_id,
        summary=summary,
        idempotency_key=f"goal_wake:{reason.value}:{continuation_id}:{idempotency_digest}",
        metadata={"wake": wake},
    )


def _internal_summary(reason: WakeReason, payload: Mapping[str, Any]) -> str:
    if reason is WakeReason.TIMER_FIRED:
        return _required_string(payload, "purpose")
    if reason is WakeReason.WAIT_STALE:
        return _required_string(payload, "wait_summary")
    if reason is WakeReason.SYSTEM_RECHECK:
        return _required_string(payload, "purpose")
    raise GoalServiceError(f"No continuation summary contract for {reason.value}")


def _wake_timer_job_id(
    reason: WakeReason,
    continuation_id: str,
    branch_id: str | None,
) -> str | None:
    if reason is WakeReason.TIMER_FIRED and branch_id is not None:
        return goal_timer_job_id(continuation_id, branch_id)
    if reason is WakeReason.SYSTEM_RECHECK:
        return goal_timer_job_id(continuation_id, "system_recheck")
    return None


def _required_string(payload: Mapping[str, Any], field: str) -> str:
    value = payload.get(field)
    if not isinstance(value, str) or not value or value != value.strip():
        raise GoalServiceError(f"{field} must be a non-empty exact string")
    return value


def _optional_string(payload: Mapping[str, Any], field: str) -> str | None:
    value = payload.get(field)
    if value is None:
        return None
    return _required_string(payload, field)


__all__ = [
    "WakeResult",
    "wake_goal",
]
