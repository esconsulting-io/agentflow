"""Bridge goal continuations into Syncly workflow infrastructure."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from framework.exceptions import ToolError
from framework.goals.models import (
    GoalCheckpoint,
    GoalContinuationCreate,
    GoalContinuationData,
    GoalSnapshot,
    merge_json_objects,
)
from framework.services.goal_service import GoalService, GoalServiceError
from framework.utils.graphql_helper import execute_graphql

AGENTFLOW_GOAL_CONTINUATION_CONTEXT_KEY = "agentflowGoalContinuation"
_TOOL_NAME = "goal_continuation"
_ACCEPTED_DUPLICATE_REASON = "duplicate_entry"
_ACTIVE_WORKFLOW_STATUS = "ACTIVE"

LIST_GOAL_CONTINUATION_WORKFLOWS_QUERY = """
query ListGoalContinuationWorkflows {
  journeys {
    uuid
    name
    objectType
    workflowType
    status
    metadata
  }
}
"""

FIRE_GOAL_CONTINUATION_WORKFLOW_MUTATION = """
mutation FireGoalContinuationWorkflow($input: FireDirectEntryInput!) {
  fireDirectEntry(input: $input) {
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
class GoalContinuationWorkflowResult:
    """Persisted continuation plus the API workflow entry result."""

    continuation: GoalContinuationData
    workflow_entry: dict[str, Any]
    snapshot: GoalSnapshot


@dataclass(frozen=True, slots=True)
class GoalContinuationWorkflow:
    """Workflow catalog item that can own an AgentFlow goal continuation."""

    key: str
    workflow_id: str
    name: str
    description: str | None
    object_type: str
    workflow_type: str
    requires_object_id: bool
    expected_event: dict[str, Any]

    def to_tool_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "continuation_key": self.key,
            "name": self.name,
            "object_type": self.object_type,
            "requires_object_id": self.requires_object_id,
        }
        if self.description is not None:
            payload["description"] = self.description
        if self.expected_event:
            payload["expected_event"] = dict(self.expected_event)
        return payload


async def list_goal_continuation_workflows_via_api() -> list[GoalContinuationWorkflow]:
    """Return active workflows tagged as goal continuation workflows."""
    result = await execute_graphql(
        "ListGoalContinuationWorkflows",
        LIST_GOAL_CONTINUATION_WORKFLOWS_QUERY,
        {},
        tool_name=_TOOL_NAME,
    )
    journeys = result.get("journeys") if isinstance(result, dict) else None
    if not isinstance(journeys, list):
        raise ToolError("Goal continuation workflow catalog response missing journeys", tool_name=_TOOL_NAME)
    return _catalog_from_journeys(journeys)


async def resolve_goal_continuation_workflow(continuation_key: str) -> GoalContinuationWorkflow:
    """Resolve a user/model-facing continuation key to the underlying journey id."""
    key = _canonical_string(continuation_key, "continuation_key")
    matches = [workflow for workflow in await list_goal_continuation_workflows_via_api() if workflow.key == key]
    if not matches:
        raise ToolError(
            f"No active goal continuation option found for continuation_key {key!r}",
            tool_name=_TOOL_NAME,
            is_retryable=False,
            error_type="GOAL_CONTINUATION_WORKFLOW_NOT_FOUND",
        )
    if len(matches) > 1:
        raise ToolError(
            f"Multiple active goal continuation options use continuation_key {key!r}",
            tool_name=_TOOL_NAME,
            is_retryable=False,
            error_type="GOAL_CONTINUATION_WORKFLOW_AMBIGUOUS",
        )
    return matches[0]


async def request_goal_continuation_workflow(
    payload: GoalContinuationCreate,
    *,
    user_id: str,
    object_id: str | None = None,
) -> GoalContinuationWorkflowResult:
    """Create a continuation, then enter the configured Syncly workflow."""
    if payload.workflow_id is None:
        raise ToolError(
            "workflow_id is required to request a goal continuation workflow",
            tool_name=_TOOL_NAME,
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )

    continuation = await GoalService.create_continuation(payload)
    workflow_entry: dict[str, Any] | None = None
    close_continuation_on_error = continuation.workflow_run_id is None
    try:
        updated_continuation = continuation
        if continuation.workflow_run_id is None:
            workflow_entry = await fire_goal_continuation_workflow_via_api(
                continuation,
                user_id=user_id,
                object_id=object_id,
            )
            workflow_run_id = _required_entry_workflow_run_id(workflow_entry)
            updated_continuation = await GoalService.record_continuation_workflow_run_id(
                continuation.id,
                workflow_run_id,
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
                idempotency_key=f"goal_continuation_wait:{updated_continuation.id}",
                metadata={
                    "continuation_id": updated_continuation.id,
                    "workflow_run_id": updated_continuation.workflow_run_id,
                },
            ),
        )
        if snapshot.goal.status != "waiting":
            raise GoalServiceError("Goal continuation checkpoint did not mark the goal as waiting")
    except Exception:
        if close_continuation_on_error:
            await GoalService.close_continuation(continuation.id, status="failed")
        raise
    if workflow_entry is None:
        raise ToolError(
            "Goal continuation workflow entry was not recorded",
            tool_name=_TOOL_NAME,
            is_retryable=False,
            error_type="GOAL_CONTINUATION_WORKFLOW_RESPONSE_INVALID",
        )
    return GoalContinuationWorkflowResult(
        continuation=updated_continuation,
        workflow_entry=workflow_entry,
        snapshot=snapshot,
    )


async def fire_goal_continuation_workflow_via_api(
    continuation: GoalContinuationData,
    *,
    user_id: str,
    object_id: str | None = None,
) -> dict[str, Any]:
    """Enter the workflow that owns the external wait for this continuation."""
    journey_uuid = _canonical_string(continuation.workflow_id, "continuation.workflow_id")
    input_payload: dict[str, Any] = {
        "journeyUuid": journey_uuid,
        "triggerContext": {
            AGENTFLOW_GOAL_CONTINUATION_CONTEXT_KEY: {
                "continuationId": continuation.id,
                "idempotencyKey": continuation.idempotency_key or continuation.id,
                "metadata": _continuation_metadata(continuation),
                "summary": continuation.summary,
                "userId": _canonical_string(user_id, "user_id"),
            }
        },
    }
    if object_id is not None:
        input_payload["objectId"] = _canonical_string(object_id, "object_id")

    result = await execute_graphql(
        "FireGoalContinuationWorkflow",
        FIRE_GOAL_CONTINUATION_WORKFLOW_MUTATION,
        {"input": input_payload},
        tool_name=_TOOL_NAME,
        prefer_internal_auth=True,
    )
    return _required_entry_result(result)


def _continuation_metadata(continuation: GoalContinuationData) -> dict[str, Any]:
    metadata = merge_json_objects(
        continuation.extra_metadata,
        {
            "conversationId": continuation.conversation_id,
            "goalId": continuation.goal_id,
            "goalVersion": continuation.goal_version,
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
    payload = response.get("fireDirectEntry") if isinstance(response, dict) else None
    if not isinstance(payload, dict):
        raise ToolError("Goal continuation workflow response missing fireDirectEntry", tool_name=_TOOL_NAME)

    if payload.get("entered") is True or payload.get("reason") == _ACCEPTED_DUPLICATE_REASON:
        _required_entry_workflow_run_id(payload)
        return payload

    reason = payload.get("reason") if isinstance(payload.get("reason"), str) else "unknown"
    raise ToolError(
        f"Goal continuation workflow entry was not accepted: {reason}",
        tool_name=_TOOL_NAME,
        is_retryable=False,
        error_type="GOAL_CONTINUATION_WORKFLOW_REJECTED",
    )


def _required_entry_workflow_run_id(workflow_entry: dict[str, Any]) -> str:
    value = workflow_entry.get("instanceUuid")
    if value is None:
        raise ToolError(
            "Goal continuation workflow response missing instanceUuid",
            tool_name=_TOOL_NAME,
            is_retryable=False,
            error_type="GOAL_CONTINUATION_WORKFLOW_RESPONSE_INVALID",
        )
    return _canonical_string(value, "workflow_entry.instanceUuid")


def _catalog_from_journeys(journeys: list[Any]) -> list[GoalContinuationWorkflow]:
    catalog: list[GoalContinuationWorkflow] = []
    for journey in journeys:
        workflow = _catalog_item_from_journey(journey)
        if workflow is not None:
            catalog.append(workflow)
    return sorted(catalog, key=lambda workflow: (workflow.name.lower(), workflow.key))


def _catalog_item_from_journey(journey: Any) -> GoalContinuationWorkflow | None:
    if not isinstance(journey, dict) or journey.get("status") != _ACTIVE_WORKFLOW_STATUS:
        return None
    metadata = journey.get("metadata")
    if not isinstance(metadata, dict):
        return None
    config = metadata.get(AGENTFLOW_GOAL_CONTINUATION_CONTEXT_KEY)
    if not isinstance(config, dict):
        return None

    object_type = _canonical_string(journey.get("objectType"), "journey.objectType")
    return GoalContinuationWorkflow(
        key=_canonical_string(config.get("key"), "metadata.agentflowGoalContinuation.key"),
        workflow_id=_canonical_string(journey.get("uuid"), "journey.uuid"),
        name=_canonical_string(journey.get("name"), "journey.name"),
        description=_optional_canonical_string(
            config.get("description"),
            "metadata.agentflowGoalContinuation.description",
        ),
        object_type=object_type,
        workflow_type=_canonical_string(journey.get("workflowType"), "journey.workflowType"),
        requires_object_id=_required_boolean(
            config.get("requiresObjectId"),
            "metadata.agentflowGoalContinuation.requiresObjectId",
        ),
        expected_event=_optional_json_object(
            config.get("expectedEvent"),
            "metadata.agentflowGoalContinuation.expectedEvent",
        ),
    )


def _optional_canonical_string(value: Any, field_name: str) -> str | None:
    if value is None:
        return None
    return _canonical_string(value, field_name)


def _optional_json_object(value: Any, field_name: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ToolError(
            f"{field_name} must be a JSON object",
            tool_name=_TOOL_NAME,
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )
    return dict(value)


def _required_boolean(value: Any, field_name: str) -> bool:
    if not isinstance(value, bool):
        raise ToolError(
            f"{field_name} must be a boolean",
            tool_name=_TOOL_NAME,
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )
    return value


def _canonical_string(value: str | None, field_name: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ToolError(
            f"{field_name} must be a non-empty exact string",
            tool_name=_TOOL_NAME,
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )
    return value


__all__ = [
    "AGENTFLOW_GOAL_CONTINUATION_CONTEXT_KEY",
    "FIRE_GOAL_CONTINUATION_WORKFLOW_MUTATION",
    "LIST_GOAL_CONTINUATION_WORKFLOWS_QUERY",
    "GoalContinuationWorkflow",
    "GoalContinuationWorkflowResult",
    "fire_goal_continuation_workflow_via_api",
    "list_goal_continuation_workflows_via_api",
    "request_goal_continuation_workflow",
    "resolve_goal_continuation_workflow",
]
