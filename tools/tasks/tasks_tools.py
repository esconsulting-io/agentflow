from __future__ import annotations

from typing import Annotated, Any, Literal, TypeVar

from pydantic import Field

from framework.base_client import depends_on_client
from framework.context.tool_context import get_user_id
from framework.decorators import tool
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.utils.graphql_helper import execute_graphql
from framework.utils.validation import require_int_range_tool

# Type alias for due date operator enum - generates proper OpenAI schema enum
DueAtOperator = Literal["before", "after", "on", "between"]
TaskPriority = Literal["high", "medium", "low"]
TaskSortField = Literal["name", "createdAt", "record", "dueDate", "priority"]
SortOrder = Literal["asc", "desc"]
TaskUserScope = Literal["assigned_or_created_by_me", "assigned_to_me", "created_by_me"]

logger = get_logger()

_Choice = TypeVar("_Choice", bound=str)

MAX_TASK_NAME_CHARS = 300
MAX_TASK_DESCRIPTION_CHARS = 10000
MAX_TASK_ID_CHARS = 128
MAX_TASK_DATE_CHARS = 64
MAX_TASK_ASSIGNEES = 50
MAX_TASK_UUID_FILTERS = 100
MAX_TASK_LIMIT = 200
MAX_TASK_ORDER = 1_000_000
ALLOWED_TASK_SOURCES: tuple[Literal["syncly"], ...] = ("syncly",)
ALLOWED_TASK_PRIORITIES: tuple[TaskPriority, ...] = ("high", "medium", "low")
ALLOWED_RECORD_TYPES: tuple[Literal["Account", "Opportunity", "Contact", "Lead"], ...] = (
    "Account",
    "Opportunity",
    "Contact",
    "Lead",
)
ALLOWED_DUE_AT_OPERATORS: tuple[DueAtOperator, ...] = ("before", "after", "on", "between")
ALLOWED_TASK_SORT_FIELDS: tuple[TaskSortField, ...] = ("name", "createdAt", "record", "dueDate", "priority")
ALLOWED_SORT_ORDERS: tuple[SortOrder, ...] = ("asc", "desc")
ALLOWED_TASK_USER_SCOPES: tuple[TaskUserScope, ...] = (
    "assigned_or_created_by_me",
    "assigned_to_me",
    "created_by_me",
)
DEFAULT_TASK_USER_SCOPE: TaskUserScope = "assigned_or_created_by_me"

TaskName = Annotated[str, Field(min_length=1, max_length=MAX_TASK_NAME_CHARS)]
TaskDescription = Annotated[str, Field(min_length=1, max_length=MAX_TASK_DESCRIPTION_CHARS)]
TaskId = Annotated[str, Field(min_length=1, max_length=MAX_TASK_ID_CHARS)]
TaskDate = Annotated[str, Field(min_length=1, max_length=MAX_TASK_DATE_CHARS)]
TaskOrder = Annotated[int, Field(ge=0, le=MAX_TASK_ORDER)]
TaskOffset = Annotated[int, Field(ge=0)]
TaskLimit = Annotated[int, Field(ge=1, le=MAX_TASK_LIMIT)]
TaskAssigneeIds = Annotated[list[TaskId], Field(min_length=1, max_length=MAX_TASK_ASSIGNEES)]
TaskUuidFilters = Annotated[list[TaskId], Field(min_length=1, max_length=MAX_TASK_UUID_FILTERS)]


def _require_text(value: Any, *, field_name: str, tool_name: str, max_chars: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ToolError(f"{field_name} is required", tool_name=tool_name, error_type="VALIDATION_ERROR")
    if len(value) > max_chars:
        raise ToolError(
            f"{field_name} cannot exceed {max_chars} characters",
            tool_name=tool_name,
            error_type="VALIDATION_ERROR",
        )
    return value


def _optional_text(value: Any, *, field_name: str, tool_name: str, max_chars: int) -> str | None:
    if value is None:
        return None
    return _require_text(value, field_name=field_name, tool_name=tool_name, max_chars=max_chars)


def _require_unpadded_text(value: Any, *, field_name: str, tool_name: str, max_chars: int) -> str:
    if not isinstance(value, str) or not value:
        raise ToolError(f"{field_name} is required", tool_name=tool_name, error_type="VALIDATION_ERROR")
    if value != value.strip():
        raise ToolError(
            f"{field_name} cannot contain surrounding whitespace",
            tool_name=tool_name,
            error_type="VALIDATION_ERROR",
        )
    if len(value) > max_chars:
        raise ToolError(
            f"{field_name} cannot exceed {max_chars} characters",
            tool_name=tool_name,
            error_type="VALIDATION_ERROR",
        )
    return value


def _optional_unpadded_text(value: Any, *, field_name: str, tool_name: str, max_chars: int) -> str | None:
    if value is None:
        return None
    return _require_unpadded_text(value, field_name=field_name, tool_name=tool_name, max_chars=max_chars)


def _require_id(value: Any, *, field_name: str, tool_name: str) -> str:
    return _require_unpadded_text(value, field_name=field_name, tool_name=tool_name, max_chars=MAX_TASK_ID_CHARS)


def _optional_id(value: Any, *, field_name: str, tool_name: str) -> str | None:
    if value is None:
        return None
    return _require_id(value, field_name=field_name, tool_name=tool_name)


def _validate_optional_bool(value: Any, *, field_name: str, tool_name: str) -> bool | None:
    if value is None:
        return None
    if not isinstance(value, bool):
        raise ToolError(f"{field_name} must be true or false", tool_name=tool_name, error_type="VALIDATION_ERROR")
    return value


def _validate_choice(
    value: Any,
    *,
    field_name: str,
    tool_name: str,
    allowed: tuple[_Choice, ...],
    required: bool = False,
) -> _Choice | None:
    if value is None:
        if required:
            raise ToolError(f"{field_name} is required", tool_name=tool_name, error_type="VALIDATION_ERROR")
        return None
    if value not in allowed:
        choices = ", ".join(allowed)
        raise ToolError(
            f"{field_name} must be one of: {choices}",
            tool_name=tool_name,
            error_type="VALIDATION_ERROR",
        )
    return value


def _validate_id_list(
    values: list[str] | None,
    *,
    field_name: str,
    tool_name: str,
    max_items: int,
) -> list[str] | None:
    if values is None:
        return None
    if not isinstance(values, list):
        raise ToolError(f"{field_name} must be a list of IDs", tool_name=tool_name, error_type="VALIDATION_ERROR")
    if len(values) > max_items:
        raise ToolError(
            f"{field_name} cannot include more than {max_items} IDs",
            tool_name=tool_name,
            error_type="VALIDATION_ERROR",
        )
    if not values:
        raise ToolError(
            f"{field_name} must include at least one ID",
            tool_name=tool_name,
            error_type="VALIDATION_ERROR",
        )
    validated: list[str] = []
    seen: set[str] = set()
    for value in values:
        item = _require_id(
            value,
            field_name=f"{field_name}[]",
            tool_name=tool_name,
        )
        if item in seen:
            raise ToolError(
                f"{field_name} contains duplicate ID `{item}`",
                tool_name=tool_name,
                error_type="VALIDATION_ERROR",
            )
        seen.add(item)
        validated.append(item)
    return validated


def _current_user_id(*, tool_name: str) -> str:
    user_id = get_user_id()
    if not isinstance(user_id, str) or not user_id:
        raise ToolError(
            "Current user context is required for task user scoping.",
            tool_name=tool_name,
            error_type="VALIDATION_ERROR",
            is_retryable=False,
        )
    return user_id


def _current_user_scope_filters(current_user_scope: TaskUserScope, *, tool_name: str) -> dict[str, list[str]]:
    current_user_id = _current_user_id(tool_name=tool_name)
    filters: dict[str, list[str]] = {}
    if current_user_scope in {"assigned_or_created_by_me", "assigned_to_me"}:
        filters["assignees"] = [current_user_id]
    if current_user_scope in {"assigned_or_created_by_me", "created_by_me"}:
        filters["createdBy"] = [current_user_id]
    return filters


def _visible_task_query(uuid: str, *, tool_name: str) -> dict[str, Any]:
    # Exact task reads and mutations use the broad default Tasks page scope so
    # tasks found through either narrower list scope remain actionable by UUID.
    return {
        "offset": 0,
        "limit": 1,
        "uuids": [uuid],
        **_current_user_scope_filters(DEFAULT_TASK_USER_SCOPE, tool_name=tool_name),
    }


def _validate_record_pair(
    record_type: str | None,
    record_uuid: str | None,
    *,
    tool_name: str,
) -> tuple[str | None, str | None]:
    record_type = _validate_choice(
        record_type,
        field_name="record_type",
        tool_name=tool_name,
        allowed=ALLOWED_RECORD_TYPES,
    )
    record_uuid = _optional_id(
        record_uuid,
        field_name="record_uuid",
        tool_name=tool_name,
    )
    if bool(record_type) != bool(record_uuid):
        raise ToolError(
            "record_type and record_uuid must be provided together",
            tool_name=tool_name,
            error_type="VALIDATION_ERROR",
        )
    return record_type, record_uuid


def _validate_due_filter(
    due_at: str | None,
    due_at_end: str | None,
    due_at_operator: DueAtOperator | None,
    *,
    tool_name: str,
) -> tuple[str | None, str | None, DueAtOperator | None]:
    due_at = _optional_unpadded_text(due_at, field_name="due_at", tool_name=tool_name, max_chars=MAX_TASK_DATE_CHARS)
    due_at_end = _optional_unpadded_text(
        due_at_end,
        field_name="due_at_end",
        tool_name=tool_name,
        max_chars=MAX_TASK_DATE_CHARS,
    )
    due_at_operator = _validate_choice(
        due_at_operator,
        field_name="due_at_operator",
        tool_name=tool_name,
        allowed=ALLOWED_DUE_AT_OPERATORS,
    )
    if due_at_operator and due_at is None:
        raise ToolError(
            "due_at is required when due_at_operator is provided",
            tool_name=tool_name,
            error_type="VALIDATION_ERROR",
        )
    if due_at_end and due_at_operator != "between":
        raise ToolError(
            "due_at_end can only be used with due_at_operator='between'",
            tool_name=tool_name,
            error_type="VALIDATION_ERROR",
        )
    if due_at_operator == "between" and due_at_end is None:
        raise ToolError(
            "due_at_end is required when due_at_operator='between'",
            tool_name=tool_name,
            error_type="VALIDATION_ERROR",
        )
    if due_at and due_at_operator is None:
        due_at_operator = "on"
    return due_at, due_at_end, due_at_operator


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
      dueMeeting { uuid name startDateTime }
      record { id name type }
      assignees { userId firstName lastName email }
      createdAt
      updatedAt
    }
  }
}
"""


GET_TASK_QUERY = """
query TaskLookup($query: QueryPayload) {
  tasks(query: $query) {
    data {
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
}
"""


CHANGE_TASK_NAME_MUTATION = """
mutation ChangeTaskName($input: ChangeTaskNameInput!) {
  changeTaskName(input: $input) {
    task {
      uuid
      name
      updatedAt
    }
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
    }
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
    }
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
    }
  }
}
"""

CHANGE_ASSIGNEES_MUTATION = """
mutation ChangeAssignees($input: ChangeAssigneesInput!) {
  changeAssignees(input: $input) {
    task {
      uuid
      assignees { userId firstName lastName email }
      updatedAt
    }
  }
}
"""


DELETE_TASK_MUTATION = """
mutation DeleteTask($input: DeleteTaskInput!) {
  deleteTask(input: $input) {
    task {
      uuid
    }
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
      dueMeeting { uuid name startDateTime }
      record { id name type }
      assignees { userId firstName lastName email }
      createdAt
      updatedAt
    }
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
    }
    data {
      uuid
      order
      name
      completedAt
      dueAt
      priority
      hasDescription
      dueMeeting { uuid name startDateTime }
      record { id name type }
      assignees { userId firstName lastName email }
      createdAt
      updatedAt
    }
  }
}
"""


# ---------- Tools ----------


async def _fetch_visible_task(uuid: str, *, tool_name: str) -> dict[str, Any] | None:
    data = await execute_graphql(
        "TaskLookup",
        GET_TASK_QUERY,
        {"query": _visible_task_query(uuid, tool_name=tool_name)},
        tool_name=tool_name,
    )
    if not isinstance(data, dict):
        raise ToolError(
            "Task lookup response is malformed.",
            tool_name=tool_name,
            error_type="GRAPHQL_RESPONSE_ERROR",
            is_retryable=True,
        )
    tasks_payload = data.get("tasks")
    if not isinstance(tasks_payload, dict):
        raise ToolError(
            "Task lookup response is missing tasks payload.",
            tool_name=tool_name,
            error_type="GRAPHQL_RESPONSE_ERROR",
            is_retryable=True,
        )
    rows = tasks_payload.get("data")
    if not isinstance(rows, list):
        raise ToolError(
            "Task lookup response is missing tasks.data.",
            tool_name=tool_name,
            error_type="GRAPHQL_RESPONSE_ERROR",
            is_retryable=True,
        )
    if not rows:
        return None
    task = rows[0]
    if not isinstance(task, dict):
        raise ToolError(
            "Task lookup response contained a malformed task.",
            tool_name=tool_name,
            error_type="GRAPHQL_RESPONSE_ERROR",
            is_retryable=True,
        )
    return task


async def _require_visible_task(uuid: str, *, tool_name: str) -> dict[str, Any]:
    task = await _fetch_visible_task(uuid, tool_name=tool_name)
    if task is None:
        raise ToolError(
            "Task is not visible in the current user's Syncly Tasks page scope.",
            tool_name=tool_name,
            error_type="VALIDATION_ERROR",
            is_retryable=False,
        )
    return task


@depends_on_client("graphql")
@tool(
    agent=["MainAgent"],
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
    name: TaskName,
    order: TaskOrder = 0,
    source: Literal["syncly"] = "syncly",
    description: TaskDescription | None = None,
    dueAt: TaskDate | None = None,
    priority: TaskPriority = "medium",
    assignee_user_ids: TaskAssigneeIds | None = None,
    record_type: Literal["Account", "Opportunity", "Contact", "Lead"] | None = None,
    record_uuid: TaskId | None = None,
    meeting_uuid: TaskId | None = None,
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
    tool_name = "create_task"
    name = _require_text(name, field_name="name", tool_name=tool_name, max_chars=MAX_TASK_NAME_CHARS)
    order = require_int_range_tool(
        order,
        field_name="order",
        tool_name=tool_name,
        minimum=0,
        maximum=MAX_TASK_ORDER,
    )
    source = _validate_choice(
        source,
        field_name="source",
        tool_name=tool_name,
        allowed=ALLOWED_TASK_SOURCES,
        required=True,
    )
    description = _optional_text(
        description,
        field_name="description",
        tool_name=tool_name,
        max_chars=MAX_TASK_DESCRIPTION_CHARS,
    )
    dueAt = _optional_unpadded_text(dueAt, field_name="dueAt", tool_name=tool_name, max_chars=MAX_TASK_DATE_CHARS)
    priority = _validate_choice(
        priority,
        field_name="priority",
        tool_name=tool_name,
        allowed=ALLOWED_TASK_PRIORITIES,
        required=True,
    )
    assignee_user_ids = _validate_id_list(
        assignee_user_ids,
        field_name="assignee_user_ids",
        tool_name=tool_name,
        max_items=MAX_TASK_ASSIGNEES,
    )
    record_type, record_uuid = _validate_record_pair(record_type, record_uuid, tool_name=tool_name)
    meeting_uuid = _optional_id(
        meeting_uuid,
        field_name="meeting_uuid",
        tool_name=tool_name,
    )
    is_agenda = _validate_optional_bool(is_agenda, field_name="is_agenda", tool_name=tool_name)
    is_follow_up = _validate_optional_bool(is_follow_up, field_name="is_follow_up", tool_name=tool_name)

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
        "Get detailed information about a specific task by UUID when it is visible in the current user's "
        "Syncly Tasks page scope. Returns the task with id, name, status, dueAt, assignees, linked records, "
        "and meeting."
    ),
    tags=["tasks", "read", "graphql"],
    group="Tasks",
    icon="document_text",
)
async def get_task(uuid: TaskId) -> dict[str, Any]:
    """
    Fetch a single task by UUID from the current user's Tasks page scope.

    Use this when the user references one specific task and you need the latest
    canonical task state (name, completion status, due date, assignees, and links).

    Display the result with ``<tasks>[task]</tasks>`` so the UI renders an
    interactive card that opens the task sidebar.
    """
    uuid = _require_id(uuid, field_name="uuid", tool_name="get_task")
    return {"task": await _require_visible_task(uuid, tool_name="get_task")}


@depends_on_client("graphql")
@tool(
    agent="TasksAgent",
    name="update_task",
    label="Update Task",
    description=(
        "Update a task visible in the current user's Syncly Tasks page scope. Supports details such as name, "
        "description, due date, or assignees. Only provided fields are changed. Returns the updated task fields."
    ),
    tags=["tasks", "update", "graphql"],
    group="Tasks",
    icon="wrench_screwdriver",
    require_approval=True,
)
async def update_task(
    uuid: TaskId,
    name: TaskName | None = None,
    description: TaskDescription | None = None,
    dueAt: TaskDate | None = None,
    priority: TaskPriority | None = None,
    assignee_user_ids: TaskAssigneeIds | None = None,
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
    tool_name = "update_task"
    uuid = _require_id(uuid, field_name="uuid", tool_name=tool_name)
    name = _optional_text(name, field_name="name", tool_name=tool_name, max_chars=MAX_TASK_NAME_CHARS)
    description = _optional_text(
        description,
        field_name="description",
        tool_name=tool_name,
        max_chars=MAX_TASK_DESCRIPTION_CHARS,
    )
    dueAt = _optional_unpadded_text(dueAt, field_name="dueAt", tool_name=tool_name, max_chars=MAX_TASK_DATE_CHARS)
    priority = _validate_choice(
        priority,
        field_name="priority",
        tool_name=tool_name,
        allowed=ALLOWED_TASK_PRIORITIES,
    )
    assignee_user_ids = _validate_id_list(
        assignee_user_ids,
        field_name="assignee_user_ids",
        tool_name=tool_name,
        max_items=MAX_TASK_ASSIGNEES,
    )

    updates: list[tuple[str, str, str, dict[str, Any]]] = []
    if name is not None:
        updates.append(("name", "ChangeTaskName", CHANGE_TASK_NAME_MUTATION, {"input": {"uuid": uuid, "name": name}}))
    if description is not None:
        updates.append(
            (
                "description",
                "ChangeTaskDescription",
                CHANGE_TASK_DESCRIPTION_MUTATION,
                {"input": {"uuid": uuid, "description": description}},
            )
        )
    if dueAt is not None:
        updates.append(
            ("dueAt", "SetDueDateTask", SET_DUE_DATE_TASK_MUTATION, {"input": {"uuid": uuid, "dueAt": dueAt}})
        )
    if priority is not None:
        updates.append(
            (
                "priority",
                "ChangeTaskPriority",
                CHANGE_TASK_PRIORITY_MUTATION,
                {"input": {"uuid": uuid, "priority": priority}},
            )
        )
    if assignee_user_ids is not None:
        updates.append(
            (
                "assignee_user_ids",
                "ChangeAssignees",
                CHANGE_ASSIGNEES_MUTATION,
                {"input": {"uuid": uuid, "assignees": assignee_user_ids}},
            )
        )

    if not updates:
        raise ToolError(
            message="No fields provided to update",
            tool_name=tool_name,
            details={"uuid": uuid},
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )

    await _require_visible_task(uuid, tool_name=tool_name)

    results = []
    applied_fields: list[str] = []
    for field_name, operation_name, mutation, variables in updates:
        try:
            data = await execute_graphql(operation_name, mutation, variables, tool_name=tool_name)
        except Exception as exc:
            if applied_fields:
                raise ToolError(
                    message=(
                        f"Task update failed while applying {field_name}; already applied: {', '.join(applied_fields)}."
                    ),
                    tool_name=tool_name,
                    details={"uuid": uuid, "applied_fields": applied_fields, "failed_field": field_name},
                    is_retryable=False,
                    error_type="PARTIAL_UPDATE_ERROR",
                ) from exc
            raise
        results.append(data)
        applied_fields.append(field_name)

    return {"updates": results}


@depends_on_client("graphql")
@tool(
    agent="TasksAgent",
    name="delete_task",
    label="Delete Task",
    description=(
        "Permanently delete a task visible in the current user's Syncly Tasks page scope. Use when the user wants "
        "to remove a task."
    ),
    tags=["tasks", "delete", "graphql"],
    group="Tasks",
    icon="trash",
    require_approval=True,
)
async def delete_task(uuid: TaskId) -> dict[str, Any]:
    """
    Permanently delete a task by UUID.

    Use this only when the user explicitly asks to remove a task. This operation
    is destructive and cannot be undone.
    """
    uuid = _require_id(uuid, field_name="uuid", tool_name="delete_task")
    await _require_visible_task(uuid, tool_name="delete_task")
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
    description=(
        "Toggle completion status for a task visible in the current user's Syncly Tasks page scope. Be sure to "
        "keep this up to date as you work through tasks. Only close out a task when the work is fully done. "
        "Returns the updated task."
    ),
    tags=["tasks", "update", "graphql"],
    group="Tasks",
    icon="check_circle",
    require_approval=True,
)
async def toggle_task(uuid: TaskId) -> dict[str, Any]:
    """
    Toggle task completion state.

    If the task is incomplete it becomes completed; if completed it becomes
    incomplete. Use when appropriate, keep task status current as you work,
    and only close out a task when the work is fully done.
    """
    uuid = _require_id(uuid, field_name="uuid", tool_name="toggle_task")
    await _require_visible_task(uuid, tool_name="toggle_task")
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
        "Retrieve tasks from Syncly. By default, returns the first page from the current user's Tasks page "
        "(tasks assigned to or created by the current user). Use current_user_scope to choose assigned-only, "
        "or created-only. Use completed=false to filter for outstanding tasks. "
        "Returns paginated tasks. Each task has uuid, name, status, dueAt, priority, and assignees."
    ),
    tags=["tasks", "list", "graphql"],
    group="Tasks",
    icon="queue_list",
)
async def list_tasks(
    completed: bool | None = None,
    current_user_scope: TaskUserScope = DEFAULT_TASK_USER_SCOPE,
    task_uuids: TaskUuidFilters | None = None,
    meeting_uuid: TaskId | None = None,
    account_id: TaskId | None = None,
    opportunity_uuid: TaskId | None = None,
    lead_uuid: TaskId | None = None,
    due_at: TaskDate | None = None,
    due_at_end: TaskDate | None = None,
    due_at_operator: DueAtOperator | None = None,
    sort_field: TaskSortField | None = None,
    sort_order: SortOrder = "asc",
    offset: TaskOffset = 0,
    limit: TaskLimit = 50,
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
        current_user_scope: Current-user assignment scope matching the Syncly Tasks page. Defaults to
            "assigned_or_created_by_me". Use "assigned_to_me" or "created_by_me" for narrower current-user
            filters.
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
        limit: Page size. Must be between 1 and 200.
    """
    tool_name = "list_tasks"
    completed = _validate_optional_bool(completed, field_name="completed", tool_name=tool_name)
    current_user_scope = _validate_choice(
        current_user_scope,
        field_name="current_user_scope",
        tool_name=tool_name,
        allowed=ALLOWED_TASK_USER_SCOPES,
        required=True,
    )
    if isinstance(offset, bool) or not isinstance(offset, int):
        raise ToolError("offset must be an integer", tool_name=tool_name, error_type="VALIDATION_ERROR")
    if offset < 0:
        raise ToolError("offset must be at least 0", tool_name=tool_name, error_type="VALIDATION_ERROR")
    limit = require_int_range_tool(
        limit,
        field_name="limit",
        tool_name=tool_name,
        minimum=1,
        maximum=MAX_TASK_LIMIT,
    )
    task_uuids = _validate_id_list(
        task_uuids,
        field_name="task_uuids",
        tool_name=tool_name,
        max_items=MAX_TASK_UUID_FILTERS,
    )
    meeting_uuid = _optional_id(meeting_uuid, field_name="meeting_uuid", tool_name=tool_name)
    account_id = _optional_id(account_id, field_name="account_id", tool_name=tool_name)
    opportunity_uuid = _optional_id(
        opportunity_uuid,
        field_name="opportunity_uuid",
        tool_name=tool_name,
    )
    lead_uuid = _optional_id(lead_uuid, field_name="lead_uuid", tool_name=tool_name)
    due_at, due_at_end, due_at_operator = _validate_due_filter(
        due_at,
        due_at_end,
        due_at_operator,
        tool_name=tool_name,
    )
    sort_field = _validate_choice(
        sort_field,
        field_name="sort_field",
        tool_name=tool_name,
        allowed=ALLOWED_TASK_SORT_FIELDS,
    )
    sort_order = _validate_choice(
        sort_order,
        field_name="sort_order",
        tool_name=tool_name,
        allowed=ALLOWED_SORT_ORDERS,
        required=True,
    )

    query_payload: dict[str, Any] = {"offset": offset, "limit": limit}

    if completed is not None:
        query_payload["completed"] = completed
    query_payload.update(_current_user_scope_filters(current_user_scope, tool_name=tool_name))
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
