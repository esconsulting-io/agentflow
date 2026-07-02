"""Goal-mode wait primitives backed by Workflow API execution."""

from __future__ import annotations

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
    objectType
    objectId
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
    object_type: str | None = None,
    object_id: str | None = None,
) -> GoalWorkflowPrimitiveResult:
    """Create an active goal continuation and run its workflow primitive."""
    primitive_value = _primitive(primitive)
    config_payload = _json_object(config, "config")
    user_id_value = _canonical_string(user_id, "user_id")
    object_type_value = _optional_canonical_string(object_type, "object_type")
    object_id_value = _optional_canonical_string(object_id, "object_id")
    if object_id_value is not None and object_type_value is None:
        raise ToolError(
            "object_type is required when object_id is provided",
            tool_name=_TOOL_NAME,
            is_retryable=False,
            error_type="VALIDATION_ERROR",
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
                object_type=object_type_value,
                object_id=object_id_value,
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

        snapshot = await GoalService.record_checkpoint(
            updated_continuation.goal_id,
            GoalCheckpoint(
                expected_version=updated_continuation.goal_version,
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
    except Exception as exc:
        if _should_close_continuation_after_request_error(exc):
            await GoalService.close_continuation(updated_continuation.id, status="failed")
        elif captured_workflow_run_id is not None and updated_continuation.workflow_run_id is None:
            try:
                await cancel_goal_workflow_instance(
                    workflow_run_id=captured_workflow_run_id,
                    reason="AgentFlow could not persist the goal continuation workflow link.",
                )
            except Exception:  # noqa: BLE001 - preserve the original workflow-entry failure when cleanup fails.
                pass
            else:
                await GoalService.close_continuation(updated_continuation.id, status="failed")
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
    object_type: str | None = None,
    object_id: str | None = None,
) -> dict[str, Any]:
    """Ask the Workflow API to compile/start a primitive for the goal continuation."""
    input_payload: dict[str, Any] = {
        "primitive": _primitive(primitive),
        "continuationId": _canonical_string(continuation.id, "continuation.id"),
        "idempotencyKey": _canonical_string(
            continuation.idempotency_key or continuation.id,
            "continuation.idempotency_key",
        ),
        "userId": _canonical_string(user_id, "user_id"),
        "summary": _canonical_string(continuation.summary, "continuation.summary", 4000),
        "config": _json_object(config, "config"),
        "metadata": _continuation_metadata(continuation, primitive=primitive),
    }
    if object_type is not None:
        input_payload["objectType"] = _canonical_string(object_type, "object_type")
    if object_id is not None:
        if object_type is None:
            raise ToolError(
                "object_type is required when object_id is provided",
                tool_name=_TOOL_NAME,
                is_retryable=False,
                error_type="VALIDATION_ERROR",
            )
        input_payload["objectId"] = _canonical_string(object_id, "object_id")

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
    workflow_run_id = _canonical_string(continuation.workflow_run_id, "continuation.workflow_run_id")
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
        _required_entry_workflow_run_id(payload)
        _required_entry_workflow_id(payload)
        return payload

    reason = payload.get("reason")
    raise ToolError(
        f"Goal workflow primitive entry failed: {reason or 'unknown reason'}",
        tool_name=_TOOL_NAME,
        is_retryable=True,
        error_type="GOAL_WORKFLOW_PRIMITIVE_ENTRY_FAILED",
    )


def _required_entry_workflow_run_id(payload: dict[str, Any]) -> str:
    return _canonical_string(payload.get("instanceUuid"), "requestAgentflowGoalWorkflowPrimitive.instanceUuid")


def _required_entry_workflow_id(payload: dict[str, Any]) -> str:
    return _canonical_string(payload.get("journeyUuid"), "requestAgentflowGoalWorkflowPrimitive.journeyUuid")


def _should_close_continuation_after_request_error(exc: Exception) -> bool:
    return isinstance(exc, ToolError) and exc.error_type == "GOAL_WORKFLOW_PRIMITIVE_ENTRY_FAILED"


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


def _canonical_string(value: Any, field_name: str, max_chars: int = 255) -> str:
    if not isinstance(value, str) or not value or value.strip() != value:
        raise ToolError(
            f"{field_name} must be a non-empty exact string",
            tool_name=_TOOL_NAME,
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )
    if len(value) > max_chars:
        raise ToolError(
            f"{field_name} cannot exceed {max_chars} characters",
            tool_name=_TOOL_NAME,
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )
    return value


def _optional_canonical_string(value: Any, field_name: str, max_chars: int = 255) -> str | None:
    if value is None:
        return None
    return _canonical_string(value, field_name, max_chars=max_chars)
