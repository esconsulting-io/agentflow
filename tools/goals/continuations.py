"""Tools that hand active-goal waits to external continuation runners."""

from __future__ import annotations

import hashlib
from typing import Annotated, Any

from pydantic import Field

from framework.decorators.tool import tool
from framework.exceptions import ToolError
from framework.goals.models import SUMMARY_MAX_CHARS, GoalContinuationCreate
from framework.services.goal_continuation_workflow import (
    list_goal_continuation_workflows_via_api,
    request_goal_continuation_workflow,
    resolve_goal_continuation_workflow,
)
from framework.services.goal_service import GoalService

_TOOL_NAME = "request_goal_continuation"
_LIST_TOOL_NAME = "list_goal_continuation_options"
_OPEN_TOOL_STATUSES = frozenset({"in_progress", "waiting"})
_MAX_ID_CHARS = 255

ContinuationSummary = Annotated[
    str,
    Field(
        min_length=1,
        max_length=SUMMARY_MAX_CHARS,
        description=(
            "User-visible description of the real-world wait, such as 'Waiting for Contact A to reply'. "
            "Do not describe internal adapters, callbacks, or implementation details."
        ),
    ),
]
ContinuationKey = Annotated[
    str,
    Field(
        min_length=1,
        max_length=_MAX_ID_CHARS,
        description="Stable key for an external continuation option returned by list_goal_continuation_options.",
    ),
]
ObjectId = Annotated[
    str | None,
    Field(
        default=None,
        max_length=_MAX_ID_CHARS,
        description="Optional object id for object-backed waits, such as a contact or account id.",
    ),
]
JsonObjectInput = Annotated[
    dict[str, Any] | None,
    Field(default=None, description="Optional JSON object passed to the continuation runner as context."),
]


def _tool_error(message: str) -> ToolError:
    return ToolError(message, tool_name=_TOOL_NAME, is_retryable=False, error_type="VALIDATION_ERROR")


def _runtime_id(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value or value.strip() != value:
        raise _tool_error(f"{field_name} is required")
    return value


def _optional_runtime_id(value: Any, field_name: str) -> str | None:
    if value is None:
        return None
    return _runtime_id(value, field_name)


def _json_object(value: dict[str, Any] | None, field_name: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise _tool_error(f"{field_name} must be a JSON object")
    return dict(value)


def _idempotency_key(*, goal_id: str, call_id: str) -> str:
    digest = hashlib.sha256(f"{goal_id}|{call_id}".encode()).hexdigest()
    return f"goal_continuation:{digest[:32]}"


@tool(
    name=_LIST_TOOL_NAME,
    agent=["MainAgent"],
    label="List Goal Continuation Options",
    description=(
        "List active external continuation options for goals. "
        "Use this before request_goal_continuation when you do not already know the correct continuation_key."
    ),
    tags=["goal", "wait", "continuation"],
    group="Goals",
    icon="agentic-playbook",
    runtime_visibility="goal_mode",
)
async def list_goal_continuation_workflows() -> dict[str, Any]:
    """List active external continuation options that can own a goal continuation."""
    workflows = await list_goal_continuation_workflows_via_api()
    return {
        "continuation_options": [workflow.to_tool_payload() for workflow in workflows],
        "count": len(workflows),
    }


@tool(
    name=_TOOL_NAME,
    agent=["MainAgent"],
    label="Wait For External Update",
    description=(
        "Put the current active goal into waiting and request an external continuation selected by continuation_key. "
        "Use this only when an active goal needs to wait for a real-world event, webhook, reply, cron, "
        "or external condition. Do not call it when an active continuation already owns the same wait, and do not "
        "use it to mark progress or complete the goal."
    ),
    tags=["goal", "wait", "continuation"],
    group="Goals",
    icon="agentic-playbook",
    runtime_visibility="goal_mode",
    require_approval=True,
    progress_updates=(("requesting_goal_continuation", "Setting the goal to wait..."),),
)
async def request_goal_continuation(
    continuation_key: ContinuationKey,
    summary: ContinuationSummary,
    object_id: ObjectId = None,
    expected_event: JsonObjectInput = None,
    metadata: JsonObjectInput = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """
    Request an external continuation for the current active goal.

    Args:
        continuation_key: Stable continuation option key returned by list_goal_continuation_options.
        summary: User-visible summary of what the goal is waiting for.
        object_id: Optional object id for object-backed waits.
        expected_event: Optional JSON object describing the expected terminal event.
        metadata: Optional JSON object with additional continuation context.

    Returns:
        Dict confirming that the continuation was created.
    """
    conversation_id = _runtime_id(kwargs.get("conversation_id"), "conversation_id")
    user_id = _runtime_id(kwargs.get("user_id"), "user_id")
    call_id = _runtime_id(kwargs.get("call_id"), "call_id")

    snapshot = await GoalService.get_active_goal(conversation_id)
    if snapshot is None:
        raise _tool_error("request_goal_continuation requires an active goal in this conversation")
    if snapshot.goal.status not in _OPEN_TOOL_STATUSES:
        raise _tool_error(f"Cannot request a continuation while the active goal is {snapshot.goal.status!r}")

    continuation_key_value = _runtime_id(continuation_key, "continuation_key")
    workflow = await resolve_goal_continuation_workflow(continuation_key_value)
    exact_object_id = _optional_runtime_id(object_id, "object_id")
    if workflow.requires_object_id and exact_object_id is None:
        raise _tool_error(f"object_id is required for continuation_key {workflow.key!r}")

    metadata_payload = _json_object(metadata, "metadata")
    metadata_payload["continuationKey"] = workflow.key
    payload = GoalContinuationCreate(
        goal_id=snapshot.goal.id,
        summary=summary,
        workflow_id=workflow.workflow_id,
        expected_event=(
            _json_object(expected_event, "expected_event") if expected_event is not None else workflow.expected_event
        ),
        idempotency_key=_idempotency_key(
            goal_id=snapshot.goal.id,
            call_id=call_id,
        ),
        metadata=metadata_payload,
    )
    result = await request_goal_continuation_workflow(
        payload,
        user_id=user_id,
        object_id=exact_object_id,
    )
    continuation = result.continuation
    return {
        "status": "requested",
        "goal_id": continuation.goal_id,
        "goal_version": result.snapshot.goal.version,
        "continuation_id": continuation.id,
        "continuation_key": workflow.key,
        "summary": continuation.summary,
    }
