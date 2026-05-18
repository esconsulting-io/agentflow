from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from config.settings import MAIN_AGENT_NAME
from framework.base_client import depends_on_client
from framework.decorators import tool
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.utils.graphql_helper import execute_graphql

# Type alias for due date operator enum - generates proper OpenAI schema enum
DueAtOperator = Literal["before", "after", "on", "between"]
TaskPriority = Literal["high", "medium", "low"]
TaskSortField = Literal["name", "createdAt", "record", "dueDate", "priority"]
SortOrder = Literal["asc", "desc"]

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
    source: Literal["syncly"] = Field("syncly", description="Source identifier")
    description: str | None = None
    dueAt: str | None = Field(None, description="ISO datetime for due date")
    priority: TaskPriority = Field("medium", description="Priority level: high, medium, or low")
    assignees: list[AssigneeInput] | None = None
    record: RecordInput | None = None


class UpdateTaskInput(BaseModel):
    uuid: str = Field(..., description="Task UUID")
    name: str | None = None
    description: str | None = None
    dueAt: str | None = None
    priority: TaskPriority | None = None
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
      priority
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
    priority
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

CHANGE_TASK_PRIORITY_MUTATION = """
mutation ChangeTaskPriority($input: ChangeTaskPriorityInput!) {
  changeTaskPriority(input: $input) {
    task {
      uuid
      priority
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
      priority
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
      priority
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
    agent=MAIN_AGENT_NAME,
    name="create_task",
    label="Create Task",
    description=(
        "Create a new task in Syncly with optional details like description, due date, "
        "and assignees. Returns the created task object with id, name, status, and other fields."
    ),
    tags=["tasks", "create", "graphql"],
    group="Tasks",
    icon="plus",
    require_approval=True,
)
async def create_task(
    name: str,
    order: int = 0,
    source: Literal["syncly"] = "syncly",
    description: str | None = None,
    dueAt: str | None = None,
    priority: TaskPriority = "medium",
    assignee_user_ids: list[str] | None = None,
    record_type: Literal["Account", "Opportunity", "Contact", "Lead"] | None = None,
    record_uuid: str | None = None,
    meeting_uuid: str | None = None,
    is_agenda: bool | None = None,
    is_follow_up: bool | None = None,
) -> dict[str, Any]:
    """
    Create a new task in Syncly.

    Args:
        name: Task name.
        order: Display position/order for the task.
        source: Source system identifier.
        description: Task description or details.
        dueAt: Due date in ISO 8601 (e.g. "2026-04-01T09:00:00Z").
        priority: Priority level for the task (high, medium, low).
        assignee_user_ids: User IDs to assign the task to.
        record_type: CRM record type to link. Use together with record_uuid.
        record_uuid: CRM record UUID to link. Use together with record_type.
        meeting_uuid: Link task to a meeting (e.g. for action items from a meeting).
        is_agenda: Mark as an agenda item for a linked meeting.
        is_follow_up: Mark as a follow-up task for a linked meeting.
    """
    input_payload: dict[str, Any] = {
        "order": order,
        "name": name,
        "source": source,
        "priority": priority,
    }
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

    return await execute_graphql(
        "NewTask",
        NEW_TASK_MUTATION,
        {"input": input_payload},
        tool_name="create_task",
    )


@depends_on_client("graphql")
@tool(
    agent="TasksAgent",
    name="get_task",
    label="Get Task",
    description=(
        "Get detailed information about a specific task by its UUID. Returns the task "
        "with id, name, status, dueAt, assignees, linked records, and meeting."
    ),
    tags=["tasks", "read", "graphql"],
    group="Tasks",
    icon="document_text",
)
async def get_task(uuid: str) -> dict[str, Any]:
    """
    Fetch a single task by UUID.

    Use this when the user references one specific task and you need the latest
    canonical task state (name, completion status, due date, assignees, and links).

    Display the result with ``<tasks>[task]</tasks>`` so the UI renders an
    interactive card that opens the task sidebar.
    """
    return await execute_graphql(
        "Task",
        GET_TASK_QUERY,
        {"uuid": uuid},
        tool_name="get_task",
    )


@depends_on_client("graphql")
@tool(
    agent="TasksAgent",
    name="update_task",
    label="Update Task",
    description=(
        "Update task details such as name, description, due date, or assignees. "
        "Only provided fields are changed. Returns the updated task fields."
    ),
    tags=["tasks", "update", "graphql"],
    group="Tasks",
    icon="wrench_screwdriver",
    require_approval=True,
)
async def update_task(
    uuid: str,
    name: str | None = None,
    description: str | None = None,
    dueAt: str | None = None,
    priority: TaskPriority | None = None,
    assignee_user_ids: list[str] | None = None,
) -> dict[str, Any]:
    """
    Update task fields. Calls the appropriate specific mutation(s) based on which fields are provided.

    Args:
        uuid: Task UUID.
        name: New task name.
        description: New task description.
        dueAt: New due date in ISO 8601.
        priority: New priority level for the task (high, medium, low).
        assignee_user_ids: New assignee list. Replaces all existing assignees — include everyone who should remain.
    """
    results = []

    # Call specific mutations based on which fields are provided
    if name is not None:
        data = await execute_graphql(
            "ChangeTaskName",
            CHANGE_TASK_NAME_MUTATION,
            {"input": {"uuid": uuid, "name": name}},
            tool_name="update_task",
        )
        results.append(data)

    if description is not None:
        data = await execute_graphql(
            "ChangeTaskDescription",
            CHANGE_TASK_DESCRIPTION_MUTATION,
            {"input": {"uuid": uuid, "description": description}},
            tool_name="update_task",
        )
        results.append(data)

    if dueAt is not None:
        data = await execute_graphql(
            "SetDueDateTask",
            SET_DUE_DATE_TASK_MUTATION,
            {"input": {"uuid": uuid, "dueAt": dueAt}},
            tool_name="update_task",
        )
        results.append(data)

    if priority is not None:
        data = await execute_graphql(
            "ChangeTaskPriority",
            CHANGE_TASK_PRIORITY_MUTATION,
            {"input": {"uuid": uuid, "priority": priority}},
            tool_name="update_task",
        )
        results.append(data)

    if assignee_user_ids is not None:
        data = await execute_graphql(
            "ChangeAssignees",
            CHANGE_ASSIGNEES_MUTATION,
            {"input": {"uuid": uuid, "assignees": assignee_user_ids}},
            tool_name="update_task",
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
    label="Delete Task",
    description="Permanently delete a task. Use when the user wants to remove a task.",
    tags=["tasks", "delete", "graphql"],
    group="Tasks",
    icon="trash",
    require_approval=True,
)
async def delete_task(uuid: str) -> dict[str, Any]:
    """
    Permanently delete a task by UUID.

    Use this only when the user explicitly asks to remove a task. This operation
    is destructive and cannot be undone.
    """
    return await execute_graphql(
        "DeleteTask",
        DELETE_TASK_MUTATION,
        {"input": {"uuid": uuid}},
        tool_name="delete_task",
    )


@depends_on_client("graphql")
@tool(
    agent="TasksAgent",
    name="toggle_task",
    label="Toggle Task Complete",
    description="Toggle task completion status between completed and incomplete. Returns the updated task.",
    tags=["tasks", "update", "graphql"],
    group="Tasks",
    icon="check_circle",
    require_approval=True,
)
async def toggle_task(uuid: str) -> dict[str, Any]:
    """
    Toggle task completion state.

    If the task is incomplete it becomes completed; if completed it becomes
    incomplete. Use when the user asks to mark done/undone.
    """
    return await execute_graphql(
        "ToggleTask",
        TOGGLE_TASK_MUTATION,
        {"input": {"uuid": uuid}},
        tool_name="toggle_task",
    )


@depends_on_client("graphql")
@tool(
    agent="TasksAgent",
    name="list_tasks",
    label="List Tasks",
    description=(
        "Retrieve tasks from Syncly. Call without parameters to get the first page of tasks. "
        "Use completed=false to filter for outstanding/incomplete tasks only. "
        "Returns paginated tasks. Each task has uuid, name, status, dueAt, priority, and assignees."
    ),
    tags=["tasks", "list", "graphql"],
    group="Tasks",
    icon="queue_list",
)
async def list_tasks(
    completed: bool | None = None,
    assignee_user_ids: list[str] | None = None,
    created_by_user_ids: list[str] | None = None,
    task_uuids: list[str] | None = None,
    meeting_uuid: str | None = None,
    account_id: str | None = None,
    opportunity_uuid: str | None = None,
    lead_uuid: str | None = None,
    due_at: str | None = None,
    due_at_end: str | None = None,
    due_at_operator: DueAtOperator | None = None,
    sort_field: TaskSortField | None = None,
    sort_order: SortOrder = "asc",
    offset: int = 0,
    limit: int = 50,
) -> dict[str, Any]:
    """
    Query tasks with flexible filtering options.

    When the user asks to inspect or edit the result in the sidebar, emit
    ``<tasks_table ref="CACHE_ID" />`` if a ``cache_id`` is available, or
    ``<tasks_table>{"taskUuids":["..."]}</tasks_table>`` using UUIDs from
    ``tasks.data``. Use ``<tasks>[...]</tasks>`` only for a short inline task
    card list in the chat transcript.

    Args:
        completed: Filter by completion status. false=incomplete, true=completed, null=all.
        assignee_user_ids: Filter by assignee user IDs.
        created_by_user_ids: Filter by creator user IDs.
        task_uuids: Restrict to an exact set of task UUIDs. Intersects with all other filters.
        meeting_uuid: Filter to tasks linked to a specific meeting.
        account_id: Filter to tasks linked to a specific account.
        opportunity_uuid: Filter to tasks linked to a specific opportunity.
        lead_uuid: Filter to tasks linked to a specific lead.
        due_at: ISO 8601 date for due date filtering. Used with due_at_operator.
        due_at_end: End date for "between" operator. Required when due_at_operator is "between".
        due_at_operator: How to apply the due date filter: "on", "before", "after", or "between".
        sort_field: Field to sort by: name, createdAt, record, dueDate, or priority.
        sort_order: Sort direction. For priority, asc means high -> medium -> low.
        offset: Pagination offset.
        limit: Page size. The API caps this at 200.
    """
    bounded_limit = min(max(limit, 1), 200)
    query_payload: dict[str, Any] = {"offset": offset, "limit": bounded_limit}

    if completed is not None:
        query_payload["completed"] = completed
    if assignee_user_ids is not None:
        query_payload["assignees"] = assignee_user_ids
    if created_by_user_ids is not None:
        query_payload["createdBy"] = created_by_user_ids
    if task_uuids is not None:
        query_payload["uuids"] = task_uuids
    if meeting_uuid is not None:
        query_payload["meetingUuid"] = meeting_uuid
    if account_id is not None:
        query_payload["accountId"] = account_id
    if opportunity_uuid is not None:
        query_payload["opportunityUuid"] = opportunity_uuid
    if lead_uuid is not None:
        query_payload["leadUuid"] = lead_uuid
    if due_at is not None:
        query_payload["dueAt"] = due_at
    if due_at_end is not None:
        query_payload["dueAtEnd"] = due_at_end
    if due_at_operator is not None:
        query_payload["dueAtOperator"] = due_at_operator
    if sort_field is not None:
        query_payload["sorting"] = {"field": sort_field, "order": sort_order}

    return await execute_graphql(
        "TasksQuery",
        LIST_TASKS_QUERY,
        {"query": query_payload},
        tool_name="list_tasks",
    )
