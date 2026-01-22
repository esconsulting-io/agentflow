from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

# Type alias for due date operator enum - generates proper OpenAI schema enum
DueAtOperator = Literal["before", "after", "on", "between"]

from framework.exceptions import ToolError
from framework.base_client import depends_on_client
from framework.decorators import tool
from framework.context.tool_context import get_bearer_token
from framework.logging.enhanced_logger import get_logger
from tools.graphql.client_singleton import get_graphql_client

logger = get_logger()


# ---------- Pydantic models for tool inputs ----------


class AssigneeInput(BaseModel):
    userId: str = Field(..., description="User ID of the assignee")
    firstName: str | None = None
    lastName: str | None = None
    email: str | None = None


class RecordInput(BaseModel):
    id: str
    name: str | None = None
    type: str | None = None


class CreateTaskInput(BaseModel):
    name: str = Field(..., description="Task name")
    order: int = Field(0, description="Position/order for the task")
    source: str = Field("syncly", description="Source identifier")
    description: str | None = None
    dueAt: str | None = Field(None, description="ISO datetime for due date")
    assignees: list[AssigneeInput] | None = None
    record: RecordInput | None = None


class UpdateTaskInput(BaseModel):
    uuid: str = Field(..., description="Task UUID")
    name: str | None = None
    description: str | None = None
    dueAt: str | None = None
    order: int | None = None
    assignees: list[AssigneeInput] | None = None
    record: RecordInput | None = None


# ---------- GraphQL documents ----------


NEW_TASK_MUTATION = """
mutation NewTask($input: NewTaskInput!) {
  newTask(input: $input) {
    task {
      uuid
      order
      name
      description
      hasDescription
      completedAt
      dueAt
      isAgenda
      isFollowUp
      dueMeeting { uuid name startDateTime __typename }
      record { id name type __typename }
      assignees { userId firstName lastName email __typename }
      createdAt
      updatedAt
      __typename
    }
    __typename
  }
}
"""


GET_TASK_QUERY = """
query Task($uuid: ID!) {
  task(uuid: $uuid) {
    uuid
    order
    name
    description
    hasDescription
    completedAt
    dueAt
    isAgenda
    isFollowUp
    dueMeeting { uuid name startDateTime __typename }
    record { id name type __typename }
    assignees { userId firstName lastName email __typename }
    createdAt
    updatedAt
    __typename
  }
}
"""


CHANGE_TASK_NAME_MUTATION = """
mutation ChangeTaskName($input: ChangeTaskNameInput!) {
  changeTaskName(input: $input) {
    task {
      uuid
      name
      updatedAt
      __typename
    }
    __typename
  }
}
"""

CHANGE_TASK_DESCRIPTION_MUTATION = """
mutation ChangeTaskDescription($input: ChangeTaskDescriptionInput!) {
  changeTaskDescription(input: $input) {
    task {
      uuid
      description
      hasDescription
      updatedAt
      __typename
    }
    __typename
  }
}
"""

SET_DUE_DATE_TASK_MUTATION = """
mutation SetDueDateTask($input: SetDueDateTaskInput!) {
  setDueDateTask(input: $input) {
    task {
      uuid
      dueAt
      updatedAt
      __typename
    }
    __typename
  }
}
"""

CHANGE_ASSIGNEES_MUTATION = """
mutation ChangeAssignees($input: ChangeAssigneesInput!) {
  changeAssignees(input: $input) {
    task {
      uuid
      assignees { userId firstName lastName email __typename }
      updatedAt
      __typename
    }
    __typename
  }
}
"""


DELETE_TASK_MUTATION = """
mutation DeleteTask($input: DeleteTaskInput!) {
  deleteTask(input: $input) {
    task {
      uuid
      __typename
    }
    __typename
  }
}
"""


TOGGLE_TASK_MUTATION = """
mutation ToggleTask($input: ToggleTaskInput!) {
  toggleTask(input: $input) {
    task {
      uuid
      order
      name
      description
      hasDescription
      completedAt
      dueAt
      isAgenda
      isFollowUp
      dueMeeting { uuid name startDateTime __typename }
      record { id name type __typename }
      assignees { userId firstName lastName email __typename }
      createdAt
      updatedAt
      __typename
    }
    __typename
  }
}
"""


LIST_TASKS_QUERY = """
query TasksQuery($query: QueryPayload) {
  tasks(query: $query) {
    pagination {
      offset
      limit
      total
      __typename
    }
    data {
      uuid
      order
      name
      completedAt
      dueAt
      hasDescription
      dueMeeting { uuid name startDateTime __typename }
      record { id name type __typename }
      assignees { userId firstName lastName email __typename }
      createdAt
      updatedAt
      __typename
    }
    __typename
  }
}
"""


# ---------- Tools ----------


@depends_on_client("graphql")
@tool(
    agent="TasksAgent",
    name="create_task",
    description="Create a new task in Syncly with optional details like description, due date, and assignees.",
    tags=["tasks", "create", "graphql"],
    group="Tasks",
    icon="plus",
)
async def create_task(
    name: str,
    order: int = 0,
    source: str = "syncly",
    description: str | None = None,
    dueAt: str | None = None,
    assignee_user_ids: list[str] | None = None,
    record_type: str | None = None,
    record_uuid: str | None = None,
    meeting_uuid: str | None = None,
    is_agenda: bool | None = None,
    is_follow_up: bool | None = None,
) -> dict[str, Any]:
    """
    Create a new task in Syncly.
    
    Args:
        name: Task name (required)
        order: Position/order for the task
        source: Source identifier (default: "syncly")
        description: Task description
        dueAt: ISO datetime for due date
        assignee_user_ids: Array of user IDs to assign the task to
        record_type: CRM record type (e.g., "Account", "Opportunity", "Lead")
        record_uuid: CRM record UUID
        meeting_uuid: Meeting UUID if task is associated with a meeting
        is_agenda: Whether this is an agenda item
        is_follow_up: Whether this is a follow-up task
    """
    client = await get_graphql_client()

    input_payload: dict[str, Any] = {"order": order, "name": name, "source": source}
    if description is not None:
        input_payload["description"] = description
    if dueAt is not None:
        input_payload["dueAt"] = dueAt
    if assignee_user_ids is not None:
        input_payload["assignees"] = assignee_user_ids
    if record_type is not None:
        input_payload["recordType"] = record_type
    if record_uuid is not None:
        input_payload["recordUuid"] = record_uuid
    if meeting_uuid is not None:
        input_payload["meetingUuid"] = meeting_uuid
    if is_agenda is not None:
        input_payload["isAgenda"] = is_agenda
    if is_follow_up is not None:
        input_payload["isFollowUp"] = is_follow_up

    if client is None:
        raise ToolError("GraphQL client not available", tool_name="create_task")
    bearer_token = get_bearer_token()
    data = await client.execute("NewTask", NEW_TASK_MUTATION, {"input": input_payload}, profile="default", bearer_token_override=bearer_token)
    return data


@depends_on_client("graphql")
@tool(
    agent="TasksAgent",
    name="get_task",
    description="Get detailed information about a specific task by its UUID.",
    tags=["tasks", "read", "graphql"],
    group="Tasks",
    icon="document_text",
)
async def get_task(uuid: str) -> dict[str, Any]:
    client = await get_graphql_client()
    if client is None:
        raise ToolError("GraphQL client not available", tool_name="get_task")
    bearer_token = get_bearer_token()
    data = await client.execute("Task", GET_TASK_QUERY, {"uuid": uuid}, profile="default", bearer_token_override=bearer_token)
    return data


@depends_on_client("graphql")
@tool(
    agent="TasksAgent",
    name="update_task",
    description="Update task details such as name, description, due date, or assignees.",
    tags=["tasks", "update", "graphql"],
    group="Tasks",
    icon="wrench_screwdriver",
)
async def update_task(
    uuid: str,
    name: str | None = None,
    description: str | None = None,
    dueAt: str | None = None,
    assignee_user_ids: list[str] | None = None,
) -> dict[str, Any]:
    """
    Update task fields. Calls the appropriate specific mutation(s) based on which fields are provided.
    
    Args:
        uuid: Task UUID (required)
        name: New task name
        description: New task description
        dueAt: New due date (ISO datetime)
        assignee_user_ids: New array of assignee user IDs (replaces existing assignees)
    """
    client = await get_graphql_client()
    if client is None:
        raise ToolError("GraphQL client not available", tool_name="update_task")
    
    bearer_token = get_bearer_token()
    results = []
    
    # Call specific mutations based on which fields are provided
    if name is not None:
        data = await client.execute(
            "ChangeTaskName",
            CHANGE_TASK_NAME_MUTATION,
            {"input": {"uuid": uuid, "name": name}},
            profile="default",
            bearer_token_override=bearer_token,
        )
        results.append(data)
    
    if description is not None:
        data = await client.execute(
            "ChangeTaskDescription",
            CHANGE_TASK_DESCRIPTION_MUTATION,
            {"input": {"uuid": uuid, "description": description}},
            profile="default",
            bearer_token_override=bearer_token,
        )
        results.append(data)
    
    if dueAt is not None:
        data = await client.execute(
            "SetDueDateTask",
            SET_DUE_DATE_TASK_MUTATION,
            {"input": {"uuid": uuid, "dueAt": dueAt}},
            profile="default",
            bearer_token_override=bearer_token,
        )
        results.append(data)
    
    if assignee_user_ids is not None:
        data = await client.execute(
            "ChangeAssignees",
            CHANGE_ASSIGNEES_MUTATION,
            {"input": {"uuid": uuid, "assignees": assignee_user_ids}},
            profile="default",
            bearer_token_override=bearer_token,
        )
        results.append(data)
    
    if not results:
        raise ToolError(
            message="No fields provided to update",
            tool_name="update_task",
            details={"uuid": uuid},
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )
    
    # Return the last result (or combine them if needed)
    return results[-1] if len(results) == 1 else {"updates": results}


@depends_on_client("graphql")
@tool(
    agent="TasksAgent",
    name="delete_task",
    description="Permanently delete a task. Use when the user wants to remove a task.",
    tags=["tasks", "delete", "graphql"],
    group="Tasks",
    icon="trash",
)
async def delete_task(uuid: str) -> dict[str, Any]:
    client = await get_graphql_client()
    if client is None:
        raise ToolError("GraphQL client not available", tool_name="delete_task")
    bearer_token = get_bearer_token()
    data = await client.execute("DeleteTask", DELETE_TASK_MUTATION, {"input": {"uuid": uuid}}, profile="default", bearer_token_override=bearer_token)
    return data


@depends_on_client("graphql")
@tool(
    agent="TasksAgent",
    name="toggle_task",
    description="Toggle task completion status between completed and incomplete.",
    tags=["tasks", "update", "graphql"],
    group="Tasks",
    icon="check_circle",
)
async def toggle_task(uuid: str) -> dict[str, Any]:
    client = await get_graphql_client()
    if client is None:
        raise ToolError("GraphQL client not available", tool_name="toggle_task")
    variables: dict[str, Any] = {"input": {"uuid": uuid}}
    bearer_token = get_bearer_token()
    data = await client.execute("ToggleTask", TOGGLE_TASK_MUTATION, variables, profile="default", bearer_token_override=bearer_token)
    return data


@depends_on_client("graphql")
@tool(
    agent="TasksAgent",
    name="list_tasks",
    description=(
        "Retrieve tasks from Syncly. Call without parameters to get all tasks. "
        "Use completed=false to filter for outstanding/incomplete tasks only."
    ),
    tags=["tasks", "list", "graphql"],
    group="Tasks",
    icon="queue_list",
)
async def list_tasks(
    completed: bool | None = None,
    assignee_user_ids: list[str] | None = None,
    created_by_user_ids: list[str] | None = None,
    meeting_uuid: str | None = None,
    account_uuid: str | None = None,
    opportunity_uuid: str | None = None,
    lead_uuid: str | None = None,
    due_at_lower_bound: str | None = None,
    due_at_upper_bound: str | None = None,
    due_at_operator: DueAtOperator | None = None,
    offset: int = 0,
) -> dict[str, Any]:
    """
    Query tasks with flexible filtering options.
    
    Args:
        completed: Filter by completion status (false=incomplete/outstanding, true=completed, None=all)
        assignee_user_ids: Filter by assignee user IDs (array of strings)
        created_by_user_ids: Filter by creator user IDs (array of strings)
        meeting_uuid: Filter tasks associated with a specific meeting
        account_uuid: Filter tasks linked to a specific account
        opportunity_uuid: Filter tasks linked to a specific opportunity
        lead_uuid: Filter tasks linked to a specific lead
        due_at_lower_bound: Filter tasks due at or after this ISO datetime
        due_at_upper_bound: Filter tasks due at or before this ISO datetime
        due_at_operator: Operator for due date filtering ("before", "after", "on", "between")
        offset: Number of tasks to skip (for pagination)
    
    Returns:
        dict containing tasks data with pagination info
    """
    client = await get_graphql_client()
    
    # Build query payload with explicit filters matching GraphQL schema
    query_payload: dict[str, Any] = {"offset": offset}
    
    if completed is not None:
        query_payload["completed"] = completed
    if assignee_user_ids is not None:
        query_payload["assignees"] = assignee_user_ids
    if created_by_user_ids is not None:
        query_payload["createdBy"] = created_by_user_ids
    if meeting_uuid is not None:
        query_payload["meetingUuid"] = meeting_uuid
    if account_uuid is not None:
        query_payload["accountUuid"] = account_uuid
    if opportunity_uuid is not None:
        query_payload["opportunityUuid"] = opportunity_uuid
    if lead_uuid is not None:
        query_payload["leadUuid"] = lead_uuid
    if due_at_lower_bound is not None:
        query_payload["dueAtLowerBound"] = due_at_lower_bound
    if due_at_upper_bound is not None:
        query_payload["dueAtUpperBound"] = due_at_upper_bound
    if due_at_operator is not None:
        query_payload["dueAtOperator"] = due_at_operator

    variables: dict[str, Any] = {"query": query_payload}

    if client is None:
        raise ToolError("GraphQL client not available", tool_name="list_tasks")
    bearer_token = get_bearer_token()
    data = await client.execute("TasksQuery", LIST_TASKS_QUERY, variables, profile="default", bearer_token_override=bearer_token)
    return data
