# pyright: reportIndexIssue=false, reportReturnType=false
"""
Tasks endpoints - Proxy layer for the core GraphQL Tasks API.

This module provides REST-style endpoints that forward authenticated requests
to the core GraphQL API. List callers provide filters explicitly; the endpoint
does not inject an automatic current-user task filter.
"""

from collections.abc import Sequence
from typing import Any, Literal, NamedTuple

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, Field

from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user, security
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text
from framework.services.graphql_client import get_graphql_client

# Import GraphQL queries from tasks tools
from tools.tasks.tasks_tools import (
    CHANGE_ASSIGNEES_MUTATION,
    CHANGE_TASK_DESCRIPTION_MUTATION,
    CHANGE_TASK_NAME_MUTATION,
    CHANGE_TASK_PRIORITY_MUTATION,
    DEFAULT_TASK_LIMIT,
    DELETE_TASK_MUTATION,
    LIST_TASKS_QUERY,
    MAX_TASK_LIMIT,
    NEW_TASK_MUTATION,
    SET_DUE_DATE_TASK_MUTATION,
    TOGGLE_TASK_MUTATION,
)

logger = get_logger()

router = APIRouter(prefix="/tasks", tags=["Tasks"])

MAX_GRAPHQL_ERROR_MESSAGES = 3
MAX_GRAPHQL_ERROR_MESSAGE_CHARS = 300

DIRECT_GET_TASK_QUERY = """
query Task($uuid: ID!) {
  task(uuid: $uuid) {
    uuid
    order
    name
    description
    hasDescription
    completedAt
    dueAt
    priority
    isAgenda
    isFollowUp
    dueMeeting { uuid name startDateTime }
    record { id name type }
    assignees { userId firstName lastName email }
    createdAt
    updatedAt
  }
}
"""


class _TaskMutation(NamedTuple):
    operation_name: str
    field_name: str
    response_key: str
    query: str
    variables: dict[str, Any]


async def _get_task_gql_client() -> Any:
    client = await get_graphql_client()
    if not client:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="GraphQL client not available",
        )
    return client


def _bearer_token(credentials: HTTPAuthorizationCredentials | None) -> str | None:
    return credentials.credentials if credentials else None


def _graphql_error_message(errors: Any) -> str:
    if isinstance(errors, Sequence) and not isinstance(errors, str | bytes | bytearray):
        messages = []
        for error in errors[:MAX_GRAPHQL_ERROR_MESSAGES]:
            message = (
                error["message"] if isinstance(error, dict) and isinstance(error.get("message"), str) else str(error)
            )
            messages.append(redact_text(message)[:MAX_GRAPHQL_ERROR_MESSAGE_CHARS])
        if len(errors) > MAX_GRAPHQL_ERROR_MESSAGES:
            messages.append(f"{len(errors) - MAX_GRAPHQL_ERROR_MESSAGES} more errors")
        return redact_text("; ".join(messages))
    if isinstance(errors, dict) and isinstance(errors.get("message"), str):
        return redact_text(errors["message"])[:MAX_GRAPHQL_ERROR_MESSAGE_CHARS]
    return redact_text(str(errors))[:MAX_GRAPHQL_ERROR_MESSAGE_CHARS]


def _mutation_payload_from_response(result: Any, response_key: str) -> dict[str, Any]:
    if not isinstance(result, dict):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Task mutation returned a malformed response",
        )

    errors = result.get("errors")
    if errors:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Task mutation failed: {_graphql_error_message(errors)}",
        )

    mutation_payload = result.get(response_key)
    if not isinstance(mutation_payload, dict):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Task mutation response missing task payload",
        )
    return mutation_payload


def _validate_task_uuid(task: dict[str, Any], *, response_label: str, expected_uuid: str | None = None) -> str:
    task_uuid = task.get("uuid")
    if not isinstance(task_uuid, str):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"{response_label} missing task uuid",
        )
    if expected_uuid is not None and task_uuid != expected_uuid:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"{response_label} uuid mismatch",
        )
    return task_uuid


def _partial_update_detail(detail: Any, applied_fields: list[str]) -> str:
    if not applied_fields:
        return str(detail)
    return f"{detail}; applied_fields={', '.join(applied_fields)}"


def _task_from_mutation_response(result: Any, response_key: str, *, expected_uuid: str | None = None) -> dict[str, Any]:
    mutation_payload = _mutation_payload_from_response(result, response_key)
    task = mutation_payload.get("task")
    if not isinstance(task, dict):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Task mutation response missing task payload",
        )
    _validate_task_uuid(task, response_label="Task mutation response", expected_uuid=expected_uuid)
    return task


def _task_from_lookup_response(response: Any, *, expected_uuid: str) -> dict[str, Any] | None:
    if not isinstance(response, dict):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Task lookup returned a malformed response",
        )

    errors = response.get("errors")
    if errors:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Task lookup failed: {_graphql_error_message(errors)}",
        )

    if "task" not in response:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Task lookup response missing task field",
        )

    task = response["task"]
    if task is None:
        return None
    if not isinstance(task, dict):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Task lookup response contained a malformed task",
        )
    _validate_task_uuid(task, response_label="Task lookup response", expected_uuid=expected_uuid)
    return task


async def _execute_task_graphql(
    op_name: str,
    query: str,
    variables: dict[str, Any],
    credentials: HTTPAuthorizationCredentials | None,
    *,
    action_label: str,
    failure_detail: str,
    idempotent: bool = False,
) -> dict[str, Any]:
    try:
        client = await _get_task_gql_client()
        return await client.execute(
            op_name,
            query,
            variables,
            profile="default",
            bearer_token_override=_bearer_token(credentials),
            idempotent=idempotent,
        )
    except HTTPException:
        raise
    except ToolError as e:
        logger.error(
            "GraphQL error",
            event=action_label,
            data={"error": redact_text(e.message)},
            exc_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"{failure_detail}: {redact_text(e.message)}",
        ) from e
    except Exception as e:
        logger.error(
            "Unexpected GraphQL error",
            event=action_label,
            data={"error": redact_text(str(e))},
            exc_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"{failure_detail}: unexpected error",
        ) from e


async def _fetch_task_by_uuid(
    task_uuid: str,
    credentials: HTTPAuthorizationCredentials | None,
    *,
    action_label: str,
    failure_detail: str,
) -> dict[str, Any] | None:
    response = await _execute_task_graphql(
        "Task",
        DIRECT_GET_TASK_QUERY,
        {"uuid": task_uuid},
        credentials,
        action_label=action_label,
        failure_detail=failure_detail,
        idempotent=True,
    )
    return _task_from_lookup_response(response, expected_uuid=task_uuid)


# --- Request Models ---


class CreateTaskRequest(BaseModel):
    """Request body for creating a new task."""

    name: str = Field(..., description="Task name (required)")
    order: int = Field(0, description="Position/order for the task")
    source: str = Field("syncly", description="Source identifier")
    description: str | None = Field(None, description="Task description")
    dueAt: str | None = Field(None, description="ISO datetime for due date")
    priority: Literal["high", "medium", "low"] = Field(
        "medium",
        description="Priority level: high, medium, or low",
    )
    assignee_user_ids: list[str] | None = Field(None, description="Array of user IDs to assign")
    record_type: str | None = Field(None, description="CRM record type")
    record_uuid: str | None = Field(None, description="CRM record UUID")
    meeting_uuid: str | None = Field(None, description="Meeting UUID")
    is_agenda: bool | None = Field(None, description="Whether this is an agenda item")
    is_follow_up: bool | None = Field(None, description="Whether this is a follow-up task")


class UpdateTaskRequest(BaseModel):
    """Request body for updating a task."""

    name: str | None = Field(None, description="New task name")
    description: str | None = Field(None, description="New task description")
    dueAt: str | None = Field(None, description="New due date (ISO datetime)")
    priority: Literal["high", "medium", "low"] | None = Field(
        None,
        description="New priority level: high, medium, or low",
    )
    assignee_user_ids: list[str] | None = Field(None, description="New array of assignee user IDs")


# --- Endpoints ---


@router.get("/")
async def list_tasks(
    completed: bool | None = None,
    offset: int = 0,
    limit: int = Query(DEFAULT_TASK_LIMIT, ge=1, le=MAX_TASK_LIMIT),
    task_uuids: list[str] | None = Query(None, description="Restrict results to these task UUIDs"),
    sort_field: Literal["name", "createdAt", "record", "dueDate", "priority"] | None = None,
    sort_order: Literal["asc", "desc"] = "asc",
    user: AuthenticatedPrincipal = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> dict[str, Any]:
    """
    List tasks by explicit filters.

    By default, returns the first page from the upstream task API. Use query
    parameters to narrow by completion status, UUID, or sorting.

    Args:
        completed: Filter by completion status (None=all, False=incomplete, True=completed)
        offset: Number of tasks to skip (for pagination)
        limit: Maximum number of tasks to return
        task_uuids: Optional task UUIDs to include
        sort_field: Optional field to sort by
        sort_order: Sort direction when sort_field is set
        user: Current authenticated user
        credentials: HTTP Bearer credentials forwarded to the GraphQL backend

    Returns:
        Dictionary with tasks data and pagination info
    """
    # Build paginated query payload without automatic user filtering; callers opt into narrower filters.
    query_payload: dict[str, Any] = {
        "offset": offset,
        "limit": limit,
    }

    if completed is not None:
        query_payload["completed"] = completed
    if task_uuids is not None:
        query_payload["uuids"] = task_uuids
    if sort_field is not None:
        query_payload["sorting"] = {"field": sort_field, "order": sort_order}

    response = await _execute_task_graphql(
        "TasksQuery",
        LIST_TASKS_QUERY,
        {"query": query_payload},
        credentials,
        action_label="listing tasks",
        failure_detail="Failed to fetch tasks from GraphQL API",
        idempotent=True,
    )

    if not isinstance(response, dict):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Task list returned a malformed response",
        )

    errors = response.get("errors")
    if errors:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Task list failed: {_graphql_error_message(errors)}",
        )

    tasks_payload = response.get("tasks")
    if not isinstance(tasks_payload, dict):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Task list response missing tasks payload",
        )

    data = tasks_payload.get("data")
    pagination = tasks_payload.get("pagination")
    if not isinstance(data, list):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Task list response missing task data",
        )
    if not isinstance(pagination, dict):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Task list response missing pagination",
        )

    return {"data": data, "pagination": pagination}


@router.post("/")
async def create_task(
    task_data: CreateTaskRequest,
    user: AuthenticatedPrincipal = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> dict[str, Any]:
    """
    Create a new task.

    Args:
        task_data: Task creation data
        user: Current authenticated user
        credentials: HTTP Bearer credentials forwarded to the GraphQL backend

    Returns:
        Created task data
    """
    # Build input payload
    input_payload: dict[str, Any] = {
        "order": task_data.order,
        "name": task_data.name,
        "source": task_data.source,
        "priority": task_data.priority,
    }

    # Add optional fields
    if task_data.description is not None:
        input_payload["description"] = task_data.description
    if task_data.dueAt is not None:
        input_payload["dueAt"] = task_data.dueAt
    if task_data.assignee_user_ids is not None:
        input_payload["assignees"] = task_data.assignee_user_ids
    if task_data.record_type is not None:
        input_payload["recordType"] = task_data.record_type
    if task_data.record_uuid is not None:
        input_payload["recordUuid"] = task_data.record_uuid
    if task_data.meeting_uuid is not None:
        input_payload["meetingUuid"] = task_data.meeting_uuid
    if task_data.is_agenda is not None:
        input_payload["isAgenda"] = task_data.is_agenda
    if task_data.is_follow_up is not None:
        input_payload["isFollowUp"] = task_data.is_follow_up

    response = await _execute_task_graphql(
        "NewTask",
        NEW_TASK_MUTATION,
        {"input": input_payload},
        credentials,
        action_label="creating task",
        failure_detail="Failed to create task",
    )

    return {"task": _task_from_mutation_response(response, "newTask")}


@router.get("/{task_uuid}")
async def get_task(
    task_uuid: str,
    user: AuthenticatedPrincipal = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> dict[str, Any]:
    """
    Get a specific task by UUID.

    Args:
        task_uuid: Task UUID
        user: Current authenticated user
        credentials: HTTP Bearer credentials forwarded to the GraphQL backend

    Returns:
        Task data
    """
    task = await _fetch_task_by_uuid(
        task_uuid,
        credentials,
        action_label="fetching task",
        failure_detail="Failed to fetch task",
    )
    if task is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found")

    return {"task": task}


@router.patch("/{task_uuid}")
async def update_task(
    task_uuid: str,
    updates: UpdateTaskRequest,
    user: AuthenticatedPrincipal = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> dict[str, Any]:
    """
    Update task fields.

    Calls the appropriate GraphQL mutations based on which fields are provided.
    Multi-field updates are applied in request order. Already-applied fields are
    not rolled back if a later field update fails. Successful updates return a
    fresh task lookup rather than a partial mutation payload.

    Args:
        task_uuid: Task UUID
        updates: Fields to update
        user: Current authenticated user
        credentials: HTTP Bearer credentials forwarded to the GraphQL backend

    Returns:
        Updated task data
    """
    # Build mutation tasks for all provided fields, then execute them in order.
    mutations: list[_TaskMutation] = []

    if updates.name is not None:
        mutations.append(
            _TaskMutation(
                operation_name="ChangeTaskName",
                field_name="name",
                response_key="changeTaskName",
                query=CHANGE_TASK_NAME_MUTATION,
                variables={"input": {"uuid": task_uuid, "name": updates.name}},
            )
        )

    if updates.description is not None:
        mutations.append(
            _TaskMutation(
                operation_name="ChangeTaskDescription",
                field_name="description",
                response_key="changeTaskDescription",
                query=CHANGE_TASK_DESCRIPTION_MUTATION,
                variables={"input": {"uuid": task_uuid, "description": updates.description}},
            )
        )

    if updates.dueAt is not None:
        mutations.append(
            _TaskMutation(
                operation_name="SetDueDateTask",
                field_name="dueAt",
                response_key="setDueDateTask",
                query=SET_DUE_DATE_TASK_MUTATION,
                variables={"input": {"uuid": task_uuid, "dueAt": updates.dueAt}},
            )
        )

    if updates.priority is not None:
        mutations.append(
            _TaskMutation(
                operation_name="ChangeTaskPriority",
                field_name="priority",
                response_key="changeTaskPriority",
                query=CHANGE_TASK_PRIORITY_MUTATION,
                variables={"input": {"uuid": task_uuid, "priority": updates.priority}},
            )
        )

    if updates.assignee_user_ids is not None:
        mutations.append(
            _TaskMutation(
                operation_name="ChangeAssignees",
                field_name="assignee_user_ids",
                response_key="changeAssignees",
                query=CHANGE_ASSIGNEES_MUTATION,
                variables={"input": {"uuid": task_uuid, "assignees": updates.assignee_user_ids}},
            )
        )

    if not mutations:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No fields provided to update",
        )

    applied_fields: list[str] = []
    for mutation in mutations:
        try:
            result = await _execute_task_graphql(
                mutation.operation_name,
                mutation.query,
                mutation.variables,
                credentials,
                action_label="updating task",
                failure_detail="Failed to update task",
            )
            _task_from_mutation_response(result, mutation.response_key, expected_uuid=task_uuid)
        except HTTPException as exc:
            if applied_fields:
                raise HTTPException(
                    status_code=exc.status_code,
                    detail=_partial_update_detail(exc.detail, applied_fields),
                ) from exc
            raise
        applied_fields.append(mutation.field_name)

    try:
        task = await _fetch_task_by_uuid(
            task_uuid,
            credentials,
            action_label="fetching updated task",
            failure_detail="Failed to fetch updated task",
        )
    except HTTPException as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail=_partial_update_detail(exc.detail, applied_fields),
        ) from exc
    if task is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=_partial_update_detail("Task not found", applied_fields),
        )

    return {"task": task}


@router.post("/{task_uuid}/toggle")
async def toggle_task(
    task_uuid: str,
    user: AuthenticatedPrincipal = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> dict[str, Any]:
    """
    Toggle task completion status.

    Args:
        task_uuid: Task UUID
        user: Current authenticated user
        credentials: HTTP Bearer credentials forwarded to the GraphQL backend

    Returns:
        Updated task data
    """
    response = await _execute_task_graphql(
        "ToggleTask",
        TOGGLE_TASK_MUTATION,
        {"input": {"uuid": task_uuid}},
        credentials,
        action_label="toggling task",
        failure_detail="Failed to toggle task",
    )

    return {"task": _task_from_mutation_response(response, "toggleTask", expected_uuid=task_uuid)}


@router.delete("/{task_uuid}")
async def delete_task(
    task_uuid: str,
    user: AuthenticatedPrincipal = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> dict[str, Any]:
    """
    Delete a task.

    Args:
        task_uuid: Task UUID
        user: Current authenticated user
        credentials: HTTP Bearer credentials forwarded to the GraphQL backend

    Returns:
        Deletion confirmation
    """
    response = await _execute_task_graphql(
        "DeleteTask",
        DELETE_TASK_MUTATION,
        {"input": {"uuid": task_uuid}},
        credentials,
        action_label="deleting task",
        failure_detail="Failed to delete task",
    )

    # DELETE_TASK_MUTATION selects deleteTask.task.uuid; absence means the upstream envelope broke that contract.
    delete_payload = _mutation_payload_from_response(response, "deleteTask")
    deleted_task = delete_payload.get("task")
    if not isinstance(deleted_task, dict):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Task deletion response missing deleted task payload",
        )
    deleted_uuid = _validate_task_uuid(deleted_task, response_label="Task deletion response", expected_uuid=task_uuid)

    return {"success": True, "uuid": deleted_uuid}
