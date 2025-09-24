from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from config.error_handling import ToolError
from config.settings import MASTER_AGENT_NAME
from framework.base_client import depends_on_client
from framework.decorators import tool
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
    status: str | None = Field(None, description="Status value")
    assignees: list[AssigneeInput] | None = None
    record: RecordInput | None = None


class UpdateTaskInput(BaseModel):
    uuid: str = Field(..., description="Task UUID")
    name: str | None = None
    description: str | None = None
    dueAt: str | None = None
    status: str | None = None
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


UPDATE_TASK_MUTATION = """
mutation UpdateTask($uuid: ID!, $input: UpdateTaskInput!) {
  updateTask(uuid: $uuid, input: $input) {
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


DELETE_TASK_MUTATION = """
mutation DeleteTask($uuid: ID!) {
  deleteTask(uuid: $uuid) {
    success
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
    agent=MASTER_AGENT_NAME,
    name="create_task",
    description="Create a new task in Syncly via GraphQL.",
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
    status: str | None = None,
    assignees: list[dict] | None = None,
    record: dict | None = None,
) -> dict[str, Any]:
    client = await get_graphql_client()

    input_payload: dict[str, Any] = {"order": order, "name": name, "source": source}
    if description is not None:
        input_payload["description"] = description
    if dueAt is not None:
        input_payload["dueAt"] = dueAt
    if status is not None:
        input_payload["status"] = status
    if assignees is not None:
        input_payload["assignees"] = assignees
    if record is not None:
        input_payload["record"] = record

    if client is None:
        raise ToolError("GraphQL client not available", tool_name="create_task")
    data = await client.execute(
        "NewTask", NEW_TASK_MUTATION, {"input": input_payload}, profile="default"
    )
    return data


@depends_on_client("graphql")
@tool(
    agent=MASTER_AGENT_NAME,
    name="get_task",
    description="Get a task by UUID.",
    tags=["tasks", "read", "graphql"],
    group="Tasks",
    icon="document_text",
)
async def get_task(uuid: str) -> dict[str, Any]:
    client = await get_graphql_client()
    if client is None:
        raise ToolError("GraphQL client not available", tool_name="get_task")
    data = await client.execute(
        "Task", GET_TASK_QUERY, {"uuid": uuid}, profile="default"
    )
    return data


@depends_on_client("graphql")
@tool(
    agent=MASTER_AGENT_NAME,
    name="update_task",
    description="Update a task by UUID.",
    tags=["tasks", "update", "graphql"],
    group="Tasks",
    icon="wrench_screwdriver",
)
async def update_task(
    uuid: str,
    name: str | None = None,
    description: str | None = None,
    dueAt: str | None = None,
    status: str | None = None,
    order: int | None = None,
    assignees: list[dict] | None = None,
    record: dict | None = None,
) -> dict[str, Any]:
    client = await get_graphql_client()

    input_payload: dict[str, Any] = {}
    if name is not None:
        input_payload["name"] = name
    if description is not None:
        input_payload["description"] = description
    if dueAt is not None:
        input_payload["dueAt"] = dueAt
    if status is not None:
        input_payload["status"] = status
    if order is not None:
        input_payload["order"] = order
    if assignees is not None:
        input_payload["assignees"] = assignees
    if record is not None:
        input_payload["record"] = record

    if not input_payload:
        raise ToolError(
            message="No fields provided to update",
            tool_name="update_task",
            details={"uuid": uuid},
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )

    if client is None:
        raise ToolError("GraphQL client not available", tool_name="update_task")
    data = await client.execute(
        "UpdateTask",
        UPDATE_TASK_MUTATION,
        {"uuid": uuid, "input": input_payload},
        profile="default",
    )
    return data


@depends_on_client("graphql")
@tool(
    agent=MASTER_AGENT_NAME,
    name="delete_task",
    description="Delete a task by UUID.",
    tags=["tasks", "delete", "graphql"],
    group="Tasks",
    icon="trash",
)
async def delete_task(uuid: str) -> dict[str, Any]:
    client = await get_graphql_client()
    if client is None:
        raise ToolError("GraphQL client not available", tool_name="delete_task")
    data = await client.execute(
        "DeleteTask", DELETE_TASK_MUTATION, {"uuid": uuid}, profile="default"
    )
    return data


@depends_on_client("graphql")
@tool(
    agent=MASTER_AGENT_NAME,
    name="toggle_task",
    description="Toggle a task by UUID.",
    tags=["tasks", "update", "graphql"],
    group="Tasks",
    icon="check_circle",
)
async def toggle_task(uuid: str) -> dict[str, Any]:
    client = await get_graphql_client()
    if client is None:
        raise ToolError("GraphQL client not available", tool_name="toggle_task")
    variables: dict[str, Any] = {"input": {"uuid": uuid}}
    data = await client.execute(
        "ToggleTask", TOGGLE_TASK_MUTATION, variables, profile="default"
    )
    return data


@depends_on_client("graphql")
@tool(
    agent=MASTER_AGENT_NAME,
    name="list_tasks",
    description="List tasks with optional pagination.",
    tags=["tasks", "list", "graphql"],
    group="Tasks",
    icon="queue_list",
)
async def list_tasks(
    query: dict[str, Any] | None = None,
    limit: int | None = None,
    offset: int | None = None,
) -> dict[str, Any]:
    client = await get_graphql_client()
    # Build QueryPayload, allowing backward-compatible limit/offset mapping
    query_payload: dict[str, Any] = {}
    if query:
        query_payload.update(query)
    # Note: Server schema does not accept limit/offset in QueryPayload; ignore if provided

    variables: dict[str, Any] = {"query": query_payload or None}

    if client is None:
        raise ToolError("GraphQL client not available", tool_name="list_tasks")
    data = await client.execute(
        "TasksQuery", LIST_TASKS_QUERY, variables, profile="default"
    )
    return data
