"""Single entry point for durable goal wait and recovery wakes."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
import hashlib
import json
from typing import Any, Mapping

from framework.database.connection import get_current_tenant
from framework.goals.feature_policy import is_goal_feature_enabled
from framework.goals.models import (
    GOAL_ACTIVE_CONTINUATION_STATUS_VALUES,
    GOAL_ACTIVE_STATUSES,
    GoalContinuationData,
    GoalContinuationRequest,
    GoalEventType,
    GoalRunData,
    GoalSnapshot,
)
from framework.services.goal_progress_jobs import enqueue_goal_progress_follow_up
from framework.services.goal_service import (
    GoalContinuationRequestRecord,
    GoalNotFoundError,
    GoalService,
    GoalServiceError,
)
from framework.services.goal_timer_jobs import goal_timer_job_id


class WakeReason(StrEnum):
    TIMER_FIRED = "timer_fired"
    EVENT_FIRED = "event_fired"
    WAIT_STALE = "wait_stale"
    DEADLINE_OVERDUE = "deadline_overdue"
    ORPHANED_WAIT = "orphaned_wait"
    USER_CHECK_NOW = "user_check_now"
    SYSTEM_RECHECK = "system_recheck"


CONTINUATION_WAKE_REASONS = frozenset(
    {
        WakeReason.TIMER_FIRED,
        WakeReason.EVENT_FIRED,
        WakeReason.WAIT_STALE,
        WakeReason.SYSTEM_RECHECK,
    }
)
PROGRESS_WAKE_REASONS = frozenset(
    {
        WakeReason.DEADLINE_OVERDUE,
        WakeReason.ORPHANED_WAIT,
        WakeReason.USER_CHECK_NOW,
    }
)


@dataclass(frozen=True, slots=True)
class WakeResult:
    snapshot: GoalSnapshot
    record: GoalContinuationRequestRecord | None = None
    job_id: str | None = None


async def wake_goal(
    goal_id: str,
    *,
    reason: WakeReason,
    payload: dict[str, Any],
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


def continuation_wake_event_type(
    *,
    goal: GoalRunData,
    continuation: GoalContinuationData,
    payload: GoalContinuationRequest,
    reason: WakeReason,
    feature_enabled: bool,
) -> tuple[GoalEventType, str | None]:
    if not feature_enabled:
        return "continuation_ignored", "feature_disabled"
    if goal.archived_at is not None:
        return "continuation_ignored", "goal_is_archived"
    if goal.status == "paused":
        return "continuation_ignored", "goal_is_paused"
    if goal.status not in GOAL_ACTIVE_STATUSES:
        return "continuation_ignored", "goal_is_terminal"
    if continuation.status not in GOAL_ACTIVE_CONTINUATION_STATUS_VALUES:
        return "continuation_ignored", "continuation_is_closed"
    if reason is not WakeReason.EVENT_FIRED:
        if payload.actor_type != "system" or payload.actor_id is None:
            return "continuation_ignored", "system_identity_missing"
        return "continuation_requested", None
    if continuation.workflow_id is not None:
        callback_workflow_id = _nested_string(payload.metadata, "workflow", "journeyUuid")
        if callback_workflow_id is not None and callback_workflow_id != continuation.workflow_id:
            return "continuation_ignored", "workflow_mismatch"
        if continuation.workflow_run_id is None:
            return "continuation_ignored", "workflow_run_missing"
    if continuation.workflow_run_id is not None:
        callback_run_id = payload.actor_id or _nested_string(payload.metadata, "workflow", "instanceUuid")
        if callback_run_id != continuation.workflow_run_id:
            return "continuation_ignored", "workflow_run_mismatch"
    return "continuation_requested", None


def _nested_string(payload: Mapping[str, Any], parent_key: str, child_key: str) -> str | None:
    parent = payload.get(parent_key)
    if not isinstance(parent, Mapping):
        return None
    value = parent.get(child_key)
    return value if isinstance(value, str) and value else None


__all__ = [
    "WakeReason",
    "WakeResult",
    "CONTINUATION_WAKE_REASONS",
    "PROGRESS_WAKE_REASONS",
    "continuation_wake_event_type",
    "wake_goal",
]
