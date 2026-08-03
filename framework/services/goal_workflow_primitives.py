"""Goal-mode waits backed by internal timers and external event workflows."""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from framework.exceptions import ToolError
from framework.goals.models import (
    GoalCheckpoint,
    GoalContinuationCreate,
    GoalContinuationData,
    GoalSnapshot,
    merge_json_objects,
)
from framework.services.goal_service import GoalService, GoalServiceError
from framework.services.goal_timer_jobs import enqueue_goal_timer, timed_branch_configs
from framework.services.goal_wake import WakeReason
from framework.services.goal_workflow_cancellation import cancel_goal_workflow_instance
from framework.utils.graphql_helper import execute_graphql
from framework.utils.validation import validate_exact_string

GoalWorkflowPrimitiveType = Literal["delay", "wait_until", "wait_for_any"]

_TOOL_NAME = "goal_runtime_primitive"
_ACCEPTED_DUPLICATE_REASON = "duplicate_entry"

REQUEST_GOAL_WORKFLOW_PRIMITIVE_MUTATION = """
mutation RequestAgentflowGoalWorkflowPrimitive($input: RequestAgentflowGoalWorkflowPrimitiveInput!) {
  requestAgentflowGoalWorkflowPrimitive(input: $input) {
    entered
    reason
    instanceUuid
    journeyUuid
  }
}
"""


@dataclass(frozen=True, slots=True)
class GoalWorkflowPrimitiveResult:
    """Persisted continuation and resulting goal checkpoint."""

    continuation: GoalContinuationData
    snapshot: GoalSnapshot


async def request_goal_workflow_primitive(
    payload: GoalContinuationCreate,
    *,
    primitive: GoalWorkflowPrimitiveType,
    config: dict[str, Any],
    user_id: str,
) -> GoalWorkflowPrimitiveResult:
    """Create one continuation and arm its timer and event transports."""
    primitive_value = _primitive(primitive)
    config_payload = _json_object(config, "config")
    user_id_value = validate_exact_string(
        user_id,
        field_name="user_id",
        tool_name=_TOOL_NAME,
        max_length=255,
    )
    continuation = await GoalService.create_continuation(payload)
    updated_continuation = continuation
    captured_workflow_run_id: str | None = None
    try:
        event_transport = _event_transport(config_payload)
        if event_transport is not None:
            event_primitive, event_config = event_transport
            if continuation.workflow_run_id is None:
                workflow_entry = await request_goal_workflow_primitive_via_api(
                    continuation,
                    primitive=event_primitive,
                    config=event_config,
                    user_id=user_id_value,
                )
                workflow_run_id = _required_entry_workflow_run_id(workflow_entry)
                captured_workflow_run_id = workflow_run_id
                workflow_id = _required_entry_workflow_id(workflow_entry)
                updated_continuation = await GoalService.record_continuation_workflow_link(
                    continuation.id,
                    workflow_id=workflow_id,
                    workflow_run_id=workflow_run_id,
                )
        for branch_id, run_after in _timer_branches(
            continuation,
            config=config_payload,
        ):
            await enqueue_goal_timer(
                goal_id=continuation.goal_id,
                conversation_id=continuation.conversation_id,
                continuation_id=continuation.id,
                branch_id=branch_id,
                reason=WakeReason.TIMER_FIRED.value,
                payload={"branch_id": branch_id, "purpose": continuation.summary},
                user_id=user_id_value,
                run_after=run_after,
            )

        current_snapshot = await GoalService.get_goal(updated_continuation.goal_id)
        if current_snapshot is None:
            raise GoalServiceError(f"Goal {updated_continuation.goal_id} not found")
        snapshot = await GoalService.record_checkpoint(
            updated_continuation.goal_id,
            GoalCheckpoint(
                expected_version=current_snapshot.goal.version,
                outcome="wait",
                actor_type="workflow" if updated_continuation.workflow_run_id is not None else "system",
                actor_id=updated_continuation.workflow_run_id or "goal_timer",
                summary=updated_continuation.summary,
                status_message=updated_continuation.summary,
                expected_fire_at=updated_continuation.expected_fire_at,
                source_event_id=updated_continuation.workflow_run_id or updated_continuation.id,
                idempotency_key=f"goal_primitive_wait:{updated_continuation.id}",
                metadata={
                    "continuation_id": updated_continuation.id,
                    "primitive": primitive_value,
                    **(
                        {
                            "workflow_id": updated_continuation.workflow_id,
                            "workflow_run_id": updated_continuation.workflow_run_id,
                        }
                        if updated_continuation.workflow_run_id is not None
                        else {}
                    ),
                },
            ),
        )
        if snapshot.goal.status != "waiting":
            raise GoalServiceError("Goal wait checkpoint did not mark the goal as waiting")
    except Exception:
        await _close_failed_primitive_request(
            updated_continuation,
            captured_workflow_run_id=captured_workflow_run_id,
        )
        raise

    return GoalWorkflowPrimitiveResult(
        continuation=updated_continuation,
        snapshot=snapshot,
    )


async def request_goal_workflow_primitive_via_api(
    continuation: GoalContinuationData,
    *,
    primitive: GoalWorkflowPrimitiveType,
    config: dict[str, Any],
    user_id: str,
) -> dict[str, Any]:
    """Ask the Workflow API to compile/start a primitive for the goal continuation."""
    input_payload: dict[str, Any] = {
        "primitive": _primitive(primitive),
        "continuationId": validate_exact_string(
            continuation.id,
            field_name="continuation.id",
            tool_name=_TOOL_NAME,
            max_length=255,
        ),
        "idempotencyKey": validate_exact_string(
            continuation.idempotency_key or continuation.id,
            field_name="continuation.idempotency_key",
            tool_name=_TOOL_NAME,
            max_length=255,
        ),
        "userId": validate_exact_string(
            user_id,
            field_name="user_id",
            tool_name=_TOOL_NAME,
            max_length=255,
        ),
        "summary": validate_exact_string(
            continuation.summary,
            field_name="continuation.summary",
            tool_name=_TOOL_NAME,
            max_length=4000,
        ),
        "config": _json_object(config, "config"),
        "metadata": _continuation_metadata(continuation, primitive=primitive),
    }

    result = await execute_graphql(
        "RequestAgentflowGoalWorkflowPrimitive",
        REQUEST_GOAL_WORKFLOW_PRIMITIVE_MUTATION,
        {"input": input_payload},
        tool_name=_TOOL_NAME,
        prefer_internal_auth=True,
    )
    return _required_entry_result(result)


def _event_transport(
    config: dict[str, Any],
) -> tuple[GoalWorkflowPrimitiveType, dict[str, Any]] | None:
    branches = config.get("branches")
    if isinstance(branches, list):
        event_branches = [branch for branch in branches if branch["waitType"] == "event"]
        if not event_branches:
            return None
        if len(event_branches) == 1:
            return "wait_until", {key: value for key, value in event_branches[0].items() if key not in {"id", "label"}}
        return "wait_for_any", {"branches": event_branches}
    if config.get("waitType") == "event":
        return "wait_until", config
    return None


def _timer_branches(
    continuation: GoalContinuationData,
    *,
    config: dict[str, Any],
) -> list[tuple[str, datetime]]:
    return [
        (branch_id, _timer_fire_at(continuation.created_at, branch_config))
        for branch_id, branch_config in timed_branch_configs(config)
    ]


def _timer_fire_at(created_at: datetime, config: dict[str, Any]) -> datetime:
    if "durationMs" in config:
        duration_ms = _positive_int(config.get("durationMs"), "config.durationMs")
        return created_at + timedelta(milliseconds=duration_ms)
    wait_type = config.get("waitType")
    if wait_type == "timer":
        duration_value = _positive_int(config.get("durationValue"), "config.durationValue")
        duration_unit = config.get("durationUnit")
        multipliers = {
            "seconds": 1,
            "minutes": 60,
            "hours": 3600,
            "days": 86400,
        }
        if duration_unit not in multipliers:
            raise GoalServiceError("config.durationUnit must be seconds, minutes, hours, or days")
        return created_at + timedelta(seconds=duration_value * multipliers[duration_unit])
    if wait_type == "date":
        target_date = config.get("targetDate")
        if not isinstance(target_date, str):
            raise GoalServiceError("config.targetDate must be an RFC3339 string")
        parsed = datetime.fromisoformat(f"{target_date[:-1]}+00:00" if target_date.endswith("Z") else target_date)
        if parsed.tzinfo is None:
            raise GoalServiceError("config.targetDate must include a timezone")
        return parsed.astimezone(timezone.utc).replace(tzinfo=None)
    raise GoalServiceError("Timer branch waitType must be timer or date")


def _positive_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise GoalServiceError(f"{field_name} must be a positive integer")
    return value


def _continuation_metadata(
    continuation: GoalContinuationData,
    *,
    primitive: GoalWorkflowPrimitiveType,
) -> dict[str, Any]:
    metadata = merge_json_objects(
        continuation.extra_metadata,
        {
            "conversationId": continuation.conversation_id,
            "goalId": continuation.goal_id,
            "goalVersion": continuation.goal_version,
            "primitive": primitive,
        },
    )
    if continuation.expected_event:
        metadata["expectedEvent"] = continuation.expected_event
    return metadata


def _required_entry_result(response: dict[str, Any]) -> dict[str, Any]:
    payload = response.get("requestAgentflowGoalWorkflowPrimitive") if isinstance(response, dict) else None
    if not isinstance(payload, dict):
        raise ToolError("Goal workflow primitive response missing result", tool_name=_TOOL_NAME)

    if payload.get("entered") is True or payload.get("reason") == _ACCEPTED_DUPLICATE_REASON:
        return payload

    reason = payload.get("reason")
    raise ToolError(
        f"Goal workflow primitive entry failed: {reason or 'unknown reason'}",
        tool_name=_TOOL_NAME,
        is_retryable=True,
        error_type="GOAL_WORKFLOW_PRIMITIVE_ENTRY_FAILED",
    )


def _required_entry_workflow_run_id(payload: dict[str, Any]) -> str:
    return validate_exact_string(
        payload.get("instanceUuid"),
        field_name="requestAgentflowGoalWorkflowPrimitive.instanceUuid",
        tool_name=_TOOL_NAME,
        max_length=255,
    )


def _required_entry_workflow_id(payload: dict[str, Any]) -> str:
    return validate_exact_string(
        payload.get("journeyUuid"),
        field_name="requestAgentflowGoalWorkflowPrimitive.journeyUuid",
        tool_name=_TOOL_NAME,
        max_length=255,
    )


async def _close_failed_primitive_request(
    continuation: GoalContinuationData,
    *,
    captured_workflow_run_id: str | None,
) -> None:
    if continuation.workflow_run_id is None and captured_workflow_run_id is not None:
        with suppress(Exception):
            await cancel_goal_workflow_instance(
                workflow_run_id=captured_workflow_run_id,
                reason="AgentFlow goal workflow primitive setup failed before a wait checkpoint was recorded.",
            )
    with suppress(Exception):
        await GoalService.close_continuation(
            continuation.id,
            status="failed",
            actor_type="system",
            actor_id="goal_workflow_primitives",
        )


def _primitive(value: Any) -> GoalWorkflowPrimitiveType:
    if value in {"delay", "wait_until", "wait_for_any"}:
        return value
    raise ToolError(
        "primitive must be one of delay, wait_until, wait_for_any",
        tool_name=_TOOL_NAME,
        is_retryable=False,
        error_type="VALIDATION_ERROR",
    )


def _json_object(value: Any, field_name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ToolError(
            f"{field_name} must be a JSON object",
            tool_name=_TOOL_NAME,
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )
    return dict(value)
