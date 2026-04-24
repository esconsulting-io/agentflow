# pyright: reportIndexIssue=false, reportReturnType=false
"""
Tasks endpoints - Proxy layer for the core GraphQL Tasks API.

This module provides REST-style endpoints that forward authenticated requests
to the core GraphQL API. List callers provide filters explicitly; the endpoint
does not inject an automatic current-user task filter.
"""

import asyncio
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field

from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.middleware.auth0_middleware import Auth0User, get_current_user
from framework.services.graphql_client import get_graphql_client

# Import GraphQL queries from tasks tools
from tools.tasks.tasks_tools import (
    CHANGE_ASSIGNEES_MUTATION,
    CHANGE_TASK_DESCRIPTION_MUTATION,
    CHANGE_TASK_NAME_MUTATION,
    CHANGE_TASK_PRIORITY_MUTATION,
    DELETE_TASK_MUTATION,
    GET_TASK_QUERY,
    LIST_TASKS_QUERY,
    NEW_TASK_MUTATION,
    SET_DUE_DATE_TASK_MUTATION,
    TOGGLE_TASK_MUTATION,
)

logger = get_logger()

router = APIRouter(prefix="/tasks", tags=["Tasks"])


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


# --- Helper Functions ---


def extract_bearer_token(request: Request) -> str:
    """
    Extract bearer token from request Authorization header.

    Args:
        request: FastAPI request object

    Returns:
        Bearer token string (without "Bearer " prefix)

    Raises:
        HTTPException: If no token found in headers
    """
    auth_header = request.headers.get("Authorization", "")
    if not auth_header:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="No authorization token provided",
        )

    # Remove "Bearer " prefix if present
    bearer_token = auth_header.replace("Bearer ", "") if auth_header.startswith("Bearer ") else auth_header

    return bearer_token


# --- Endpoints ---


@router.get("/")
async def list_tasks(
    completed: bool | None = None,
    offset: int = 0,
    limit: int = Query(50, ge=1, le=200),
    task_uuids: list[str] | None = Query(None, description="Restrict results to these task UUIDs"),
    sort_field: Literal["name", "createdAt", "record", "dueDate", "priority"] | None = None,
    sort_order: Literal["asc", "desc"] = "asc",
    request: Request = None,
    user: Auth0User = Depends(get_current_user),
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
        request: FastAPI request object (for extracting token)
        user: Current authenticated user

    Returns:
        Dictionary with tasks data and pagination info
    """
    try:
        client = await get_graphql_client()
        if not client:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="GraphQL client not available",
            )

        # Extract Auth0 token from request
        bearer_token = extract_bearer_token(request)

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

        # Execute GraphQL query
        response = await client.execute(
            "TasksQuery",
            LIST_TASKS_QUERY,
            {"query": query_payload},
            profile="default",
            bearer_token_override=bearer_token,
        )

        # Normalize response structure
        # GraphQL returns: { tasks: { data: [...], pagination: {...} } }
        # We normalize to: { data: [...], pagination: {...} }
        if "tasks" in response:
            return {
                "data": response["tasks"].get("data", []),
                "pagination": response["tasks"].get("pagination", {}),
            }

        return {"data": [], "pagination": {"offset": offset, "limit": limit, "total": 0}}

    except ToolError as e:
        logger.error(f"GraphQL error listing tasks: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Failed to fetch tasks from GraphQL API: {e.message}",
        ) from e
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Unexpected error listing tasks: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to list tasks",
        ) from e


@router.post("/")
async def create_task(
    task_data: CreateTaskRequest,
    request: Request = None,
    user: Auth0User = Depends(get_current_user),
) -> dict[str, Any]:
    """
    Create a new task.

    Args:
        task_data: Task creation data
        request: FastAPI request object (for extracting token)
        user: Current authenticated user

    Returns:
        Created task data
    """
    try:
        client = await get_graphql_client()
        if not client:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="GraphQL client not available",
            )

        # Extract Auth0 token from request
        bearer_token = extract_bearer_token(request)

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

        # Execute GraphQL mutation
        response = await client.execute(
            "NewTask",
            NEW_TASK_MUTATION,
            {"input": input_payload},
            profile="default",
            bearer_token_override=bearer_token,
        )

        # Return normalized response
        if "newTask" in response and "task" in response["newTask"]:
            return {"task": response["newTask"]["task"]}

        return response

    except ToolError as e:
        logger.error(f"GraphQL error creating task: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Failed to create task: {e.message}",
        ) from e
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Unexpected error creating task: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to create task",
        ) from e


@router.get("/{task_uuid}")
async def get_task(
    task_uuid: str,
    request: Request = None,
    user: Auth0User = Depends(get_current_user),
) -> dict[str, Any]:
    """
    Get a specific task by UUID.

    Args:
        task_uuid: Task UUID
        request: FastAPI request object (for extracting token)
        user: Current authenticated user

    Returns:
        Task data
    """
    try:
        client = await get_graphql_client()
        if not client:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="GraphQL client not available",
            )

        # Extract Auth0 token from request
        bearer_token = extract_bearer_token(request)

        # Execute GraphQL query
        response = await client.execute(
            "Task",
            GET_TASK_QUERY,
            {"uuid": task_uuid},
            profile="default",
            bearer_token_override=bearer_token,
        )

        # Return normalized response
        if "task" in response:
            return {"task": response["task"]}

        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found")

    except ToolError as e:
        logger.error(f"GraphQL error fetching task: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Failed to fetch task: {e.message}",
        ) from e
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Unexpected error fetching task: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to fetch task",
        ) from e


@router.patch("/{task_uuid}")
async def update_task(
    task_uuid: str,
    updates: UpdateTaskRequest,
    request: Request = None,
    user: Auth0User = Depends(get_current_user),
) -> dict[str, Any]:
    """
    Update task fields.

    Calls the appropriate GraphQL mutations based on which fields are provided.

    Args:
        task_uuid: Task UUID
        updates: Fields to update
        request: FastAPI request object (for extracting token)
        user: Current authenticated user

    Returns:
        Updated task data
    """
    try:
        client = await get_graphql_client()
        if not client:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="GraphQL client not available",
            )

        # Extract Auth0 token from request
        bearer_token = extract_bearer_token(request)

        # Build mutation tasks for all provided fields, then execute concurrently
        mutations: list[tuple[str, str, dict]] = []

        if updates.name is not None:
            mutations.append(
                (
                    "ChangeTaskName",
                    CHANGE_TASK_NAME_MUTATION,
                    {"input": {"uuid": task_uuid, "name": updates.name}},
                )
            )

        if updates.description is not None:
            mutations.append(
                (
                    "ChangeTaskDescription",
                    CHANGE_TASK_DESCRIPTION_MUTATION,
                    {"input": {"uuid": task_uuid, "description": updates.description}},
                )
            )

        if updates.dueAt is not None:
            mutations.append(
                (
                    "SetDueDateTask",
                    SET_DUE_DATE_TASK_MUTATION,
                    {"input": {"uuid": task_uuid, "dueAt": updates.dueAt}},
                )
            )

        if updates.priority is not None:
            mutations.append(
                (
                    "ChangeTaskPriority",
                    CHANGE_TASK_PRIORITY_MUTATION,
                    {"input": {"uuid": task_uuid, "priority": updates.priority}},
                )
            )

        if updates.assignee_user_ids is not None:
            mutations.append(
                (
                    "ChangeAssignees",
                    CHANGE_ASSIGNEES_MUTATION,
                    {"input": {"uuid": task_uuid, "assignees": updates.assignee_user_ids}},
                )
            )

        if not mutations:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="No fields provided to update",
            )

        results = await asyncio.gather(
            *(
                client.execute(op_name, query, variables, profile="default", bearer_token_override=bearer_token)
                for op_name, query, variables in mutations
            ),
            return_exceptions=True,
        )
        # Log all mutation errors, then re-raise the first
        errors = [(mutations[i][0], result) for i, result in enumerate(results) if isinstance(result, Exception)]
        if errors:
            for op_name, err in errors:
                logger.error(f"Task mutation '{op_name}' failed for task {task_uuid}: {err}")
            raise errors[0][1]

        # Return the last result (or combined if multiple)
        if len(results) == 1:
            # Extract task from the mutation response
            mutation_key = list(results[0].keys())[0]
            if "task" in results[0][mutation_key]:
                return {"task": results[0][mutation_key]["task"]}
            return results[0]

        return {"updates": results}

    except ToolError as e:
        logger.error(f"GraphQL error updating task: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Failed to update task: {e.message}",
        ) from e
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Unexpected error updating task: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to update task",
        ) from e


@router.post("/{task_uuid}/toggle")
async def toggle_task(
    task_uuid: str,
    request: Request = None,
    user: Auth0User = Depends(get_current_user),
) -> dict[str, Any]:
    """
    Toggle task completion status.

    Args:
        task_uuid: Task UUID
        request: FastAPI request object (for extracting token)
        user: Current authenticated user

    Returns:
        Updated task data
    """
    try:
        client = await get_graphql_client()
        if not client:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="GraphQL client not available",
            )

        # Extract Auth0 token from request
        bearer_token = extract_bearer_token(request)

        # Execute GraphQL mutation
        response = await client.execute(
            "ToggleTask",
            TOGGLE_TASK_MUTATION,
            {"input": {"uuid": task_uuid}},
            profile="default",
            bearer_token_override=bearer_token,
        )

        # Return normalized response
        if "toggleTask" in response and "task" in response["toggleTask"]:
            return {"task": response["toggleTask"]["task"]}

        return response

    except ToolError as e:
        logger.error(f"GraphQL error toggling task: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Failed to toggle task: {e.message}",
        ) from e
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Unexpected error toggling task: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to toggle task",
        ) from e


@router.delete("/{task_uuid}")
async def delete_task(
    task_uuid: str,
    request: Request = None,
    user: Auth0User = Depends(get_current_user),
) -> dict[str, Any]:
    """
    Delete a task.

    Args:
        task_uuid: Task UUID
        request: FastAPI request object (for extracting token)
        user: Current authenticated user

    Returns:
        Deletion confirmation
    """
    try:
        client = await get_graphql_client()
        if not client:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="GraphQL client not available",
            )

        # Extract Auth0 token from request
        bearer_token = extract_bearer_token(request)

        # Execute GraphQL mutation
        response = await client.execute(
            "DeleteTask",
            DELETE_TASK_MUTATION,
            {"input": {"uuid": task_uuid}},
            profile="default",
            bearer_token_override=bearer_token,
        )

        # Return success confirmation
        return {"success": True, "uuid": task_uuid, "response": response}

    except ToolError as e:
        logger.error(f"GraphQL error deleting task: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Failed to delete task: {e.message}",
        ) from e
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Unexpected error deleting task: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to delete task",
        ) from e
