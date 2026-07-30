"""Goal-mode wait primitives backed by Workflow API execution."""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass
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
    """Persisted continuation plus the API workflow primitive entry result."""

    continuation: GoalContinuationData
    workflow_entry: dict[str, Any]
    snapshot: GoalSnapshot


async def request_goal_workflow_primitive(
    payload: GoalContinuationCreate,
    *,
    primitive: GoalWorkflowPrimitiveType,
    config: dict[str, Any],
    user_id: str,
) -> GoalWorkflowPrimitiveResult:
    """Create an active goal continuation and run its workflow primitive."""
    primitive_value = _primitive(primitive)
    config_payload = _json_object(config, "config")
    user_id_value = validate_exact_string(
        user_id,
        field_name="user_id",
        tool_name=_TOOL_NAME,
        max_length=255,
    )
    continuation = await GoalService.create_continuation(payload)
    workflow_entry: dict[str, Any] | None = None
    updated_continuation = continuation
    captured_workflow_run_id: str | None = None
    try:
        if continuation.workflow_run_id is None:
            workflow_entry = await request_goal_workflow_primitive_via_api(
                continuation,
                primitive=primitive_value,
                config=config_payload,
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
        else:
            workflow_entry = _workflow_entry_from_continuation(continuation)

        current_snapshot = await GoalService.get_goal(updated_continuation.goal_id)
        if current_snapshot is None:
            raise GoalServiceError(f"Goal {updated_continuation.goal_id} not found")
        snapshot = await GoalService.record_checkpoint(
            updated_continuation.goal_id,
            GoalCheckpoint(
                expected_version=current_snapshot.goal.version,
                outcome="wait",
                actor_type="workflow",
                actor_id=updated_continuation.workflow_run_id or updated_continuation.workflow_id,
                summary=updated_continuation.summary,
                status_message=updated_continuation.summary,
                source_event_id=updated_continuation.workflow_run_id or updated_continuation.id,
                idempotency_key=f"goal_primitive_wait:{updated_continuation.id}",
                metadata={
                    "continuation_id": updated_continuation.id,
                    "primitive": primitive_value,
                    "workflow_id": updated_continuation.workflow_id,
                    "workflow_run_id": updated_continuation.workflow_run_id,
                },
            ),
        )
        if snapshot.goal.status != "waiting":
            raise GoalServiceError("Goal workflow primitive checkpoint did not mark the goal as waiting")
    except Exception:
        await _close_failed_primitive_request(
            updated_continuation,
            captured_workflow_run_id=captured_workflow_run_id,
        )
        raise

    if workflow_entry is None:
        raise ToolError(
            "Goal workflow primitive entry was not recorded",
            tool_name=_TOOL_NAME,
            is_retryable=False,
            error_type="GOAL_WORKFLOW_PRIMITIVE_RESPONSE_INVALID",
        )
    return GoalWorkflowPrimitiveResult(
        continuation=updated_continuation,
        workflow_entry=workflow_entry,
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


def _workflow_entry_from_continuation(continuation: GoalContinuationData) -> dict[str, Any]:
    workflow_run_id = validate_exact_string(
        continuation.workflow_run_id,
        field_name="continuation.workflow_run_id",
        tool_name=_TOOL_NAME,
        max_length=255,
    )
    payload: dict[str, Any] = {
        "entered": True,
        "reason": "existing_continuation",
        "instanceUuid": workflow_run_id,
    }
    if continuation.workflow_id is not None:
        payload["journeyUuid"] = continuation.workflow_id
    return payload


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
    workflow_run_id = continuation.workflow_run_id or captured_workflow_run_id
    if workflow_run_id is not None:
        with suppress(Exception):
            await cancel_goal_workflow_instance(
                workflow_run_id=workflow_run_id,
                reason="AgentFlow goal workflow primitive setup failed before a wait checkpoint was recorded.",
            )
    with suppress(Exception):
        await GoalService.close_continuation(continuation.id, status="failed")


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
