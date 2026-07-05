from __future__ import annotations

from typing import Annotated, Any, Literal, TypeVar
from urllib.parse import urlparse

from pydantic import Field

from framework.base_client import depends_on_client
from framework.context.tool_context import get_agent_name, get_user_id
from framework.decorators import tool
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text
from framework.utils.graphql_helper import execute_graphql, extract_graphql_payload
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
DEFAULT_TASK_LIMIT = 25
MAX_TASK_LIMIT = 200
MAX_TASK_ORDER = 1_000_000
MAX_LINEAR_ISSUE_SOURCE_URL_CHARS = 2048
MAX_LINEAR_ISSUE_CONTEXT_CHARS = 512
ALLOWED_TASK_SOURCES: tuple[Literal["syncly"], ...] = ("syncly",)
DEFAULT_TASK_ORDER = 0
DEFAULT_TASK_SOURCE: Literal["syncly"] = "syncly"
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
ALLOWED_LINEAR_RELATED_ENTITY_TYPES = (
    "Account",
    "Opportunity",
    "Contact",
    "Lead",
    "Meeting",
    "Task",
    "Email",
    "Conversation",
)
ALLOWED_TASK_USER_SCOPES: tuple[TaskUserScope, ...] = (
    "assigned_or_created_by_me",
    "assigned_to_me",
    "created_by_me",
)
DEFAULT_TASK_LIST_SCOPE: TaskUserScope = "assigned_to_me"
DEFAULT_TASK_VISIBILITY_SCOPE: TaskUserScope = "assigned_or_created_by_me"

TaskName = Annotated[str, Field(min_length=1, max_length=MAX_TASK_NAME_CHARS)]
TaskDescription = Annotated[str, Field(min_length=1, max_length=MAX_TASK_DESCRIPTION_CHARS)]
TaskId = Annotated[str, Field(min_length=1, max_length=MAX_TASK_ID_CHARS)]
TaskDate = Annotated[str, Field(min_length=1, max_length=MAX_TASK_DATE_CHARS)]
TaskOffset = Annotated[int, Field(ge=0)]
TaskLimit = Annotated[int, Field(ge=1, le=MAX_TASK_LIMIT)]
TaskAssigneeIds = Annotated[list[TaskId], Field(min_length=1, max_length=MAX_TASK_ASSIGNEES)]
TaskUuidFilters = Annotated[list[TaskId], Field(min_length=1, max_length=MAX_TASK_UUID_FILTERS)]
LinearIssueSourceUrl = Annotated[str, Field(min_length=1, max_length=MAX_LINEAR_ISSUE_SOURCE_URL_CHARS)]
LinearRelatedEntityType = Literal[
    "Account",
    "Opportunity",
    "Contact",
    "Lead",
    "Meeting",
    "Task",
    "Email",
    "Conversation",
]


_CREATE_LINEAR_ISSUE_TOOL_NAME = "create_linear_issue"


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
        **_current_user_scope_filters(DEFAULT_TASK_VISIBILITY_SCOPE, tool_name=tool_name),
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


def _validate_source_url(value: str | None, *, tool_name: str) -> str | None:
    source_url = _optional_unpadded_text(
        value,
        field_name="source_url",
        tool_name=tool_name,
        max_chars=MAX_LINEAR_ISSUE_SOURCE_URL_CHARS,
    )
    if source_url is None:
        return None

    parsed = urlparse(source_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ToolError(
            "source_url must be an absolute http or https URL",
            tool_name=tool_name,
            error_type="VALIDATION_ERROR",
        )
    return source_url


def _validate_linear_related_entity_pair(
    related_entity_type: str | None,
    related_entity_id: str | None,
    *,
    tool_name: str,
) -> tuple[str | None, str | None]:
    related_entity_type = _validate_choice(
        related_entity_type,
        field_name="related_entity_type",
        tool_name=tool_name,
        allowed=ALLOWED_LINEAR_RELATED_ENTITY_TYPES,
    )
    related_entity_id = _optional_id(
        related_entity_id,
        field_name="related_entity_id",
        tool_name=tool_name,
    )
    if bool(related_entity_type) != bool(related_entity_id):
        raise ToolError(
            "related_entity_type and related_entity_id must be provided together",
            tool_name=tool_name,
            error_type="VALIDATION_ERROR",
        )
    return related_entity_type, related_entity_id


def _resolve_originating_agent(*, tool_name: str) -> str | None:
    return _optional_unpadded_text(
        get_agent_name(),
        field_name="originating_agent",
        tool_name=tool_name,
        max_chars=MAX_LINEAR_ISSUE_CONTEXT_CHARS,
    )


def _linear_issue_context_lines(
    *,
    source_url: str | None,
    originating_agent: str | None,
    related_entity_type: str | None,
    related_entity_id: str | None,
) -> list[str]:
    lines: list[str] = []
    if source_url is not None:
        lines.append(f"Source URL: {source_url}")
    if originating_agent is not None:
        lines.append(f"Originating agent: {originating_agent}")
    if related_entity_type is not None and related_entity_id is not None:
        lines.append(f"Related entity: {related_entity_type} {related_entity_id}")
    return lines


def _build_linear_issue_task_description(
    description: str,
    *,
    source_url: str | None,
    originating_agent: str | None,
    related_entity_type: str | None,
    related_entity_id: str | None,
) -> str:
    context_lines = _linear_issue_context_lines(
        source_url=source_url,
        originating_agent=originating_agent,
        related_entity_type=related_entity_type,
        related_entity_id=related_entity_id,
    )
    if not context_lines:
        return description

    task_description = "\n\n".join([description, "---", "Agent context", "\n".join(context_lines)])
    if len(task_description) > MAX_TASK_DESCRIPTION_CHARS:
        raise ToolError(
            f"description plus context cannot exceed {MAX_TASK_DESCRIPTION_CHARS} characters",
            tool_name=_CREATE_LINEAR_ISSUE_TOOL_NAME,
            error_type="VALIDATION_ERROR",
        )
    return task_description


def _build_linear_issue_source_record(
    *,
    source_url: str | None,
    originating_agent: str | None,
    related_entity_type: str | None,
    related_entity_id: str | None,
) -> dict[str, Any]:
    source_record: dict[str, Any] = {
        "origin": "agent_tool",
        "tool": _CREATE_LINEAR_ISSUE_TOOL_NAME,
    }
    if source_url is not None:
        source_record["sourceUrl"] = source_url
    if originating_agent is not None:
        source_record["originatingAgent"] = originating_agent
    if related_entity_type is not None and related_entity_id is not None:
        source_record["relatedEntity"] = {
            "type": related_entity_type,
            "id": related_entity_id,
        }
    return source_record


def _raise_linear_issue_graphql_error(
    stage: str,
    error: ToolError,
    *,
    syncly_task_uuid: str | None = None,
) -> None:
    details: dict[str, Any] = {
        "stage": stage,
        "upstream_tool": error.tool_name,
        "upstream_error_type": error.error_type,
    }
    if syncly_task_uuid is not None:
        details["syncly_task_created"] = True
    details["upstream_details"] = error.details

    log_data: dict[str, Any] = {
        "stage": stage,
        "upstream_tool": error.tool_name,
        "upstream_error_type": error.error_type,
        "retryable": error.is_retryable,
        "message": redact_text(error.message, max_chars=500),
    }
    if syncly_task_uuid is not None:
        log_data["syncly_task_created"] = True
        # Keep the staging task UUID out of agent-facing ToolError details, but
        # include it in server-side failure logs so operators can find orphaned
        # staging tasks when Linear export fails.
        log_data["syncly_task_uuid"] = syncly_task_uuid
    logger.warning(
        "Linear issue tool GraphQL stage failed",
        event="tasks.create_linear_issue.graphql_error",
        data=log_data,
    )

    stage_label = "create the Syncly staging task" if stage == "new_task" else "create the Linear issue"
    raise ToolError(
        f"Unable to {stage_label}: {error.message}",
        tool_name=_CREATE_LINEAR_ISSUE_TOOL_NAME,
        details=details,
        is_retryable=error.is_retryable,
        error_type=error.error_type,
    ) from error


def _raise_linear_issue_unexpected_error(
    stage: str,
    error: Exception,
    *,
    syncly_task_uuid: str | None = None,
) -> None:
    details: dict[str, Any] = {
        "stage": stage,
        "upstream_error_type": type(error).__name__,
    }
    if syncly_task_uuid is not None:
        details["syncly_task_created"] = True

    safe_message = redact_text(str(error) or type(error).__name__, max_chars=500)
    log_data: dict[str, Any] = {
        "stage": stage,
        "upstream_error_type": type(error).__name__,
        "error": safe_message,
    }
    if syncly_task_uuid is not None:
        log_data["syncly_task_created"] = True
        log_data["syncly_task_uuid"] = syncly_task_uuid
    logger.warning(
        "Linear issue tool unexpected stage failed",
        event="tasks.create_linear_issue.unexpected_error",
        data=log_data,
    )

    stage_label = "create the Syncly staging task" if stage == "new_task" else "create the Linear issue"
    raise ToolError(
        f"Unable to {stage_label}: {safe_message}",
        tool_name=_CREATE_LINEAR_ISSUE_TOOL_NAME,
        details=details,
        is_retryable=None,
        error_type="UNEXPECTED_ERROR",
    ) from error


def _extract_created_task_uuid(response: dict[str, Any]) -> str:
    payload = extract_graphql_payload(response, "newTask", tool_name=_CREATE_LINEAR_ISSUE_TOOL_NAME)
    task = payload.get("task") if isinstance(payload, dict) else None
    task_uuid = task.get("uuid") if isinstance(task, dict) else None
    if not isinstance(task_uuid, str) or not task_uuid:
        raise ToolError(
            "Syncly task creation did not return a task UUID",
            tool_name=_CREATE_LINEAR_ISSUE_TOOL_NAME,
            details={"response_keys": list(response.keys())},
            is_retryable=False,
            error_type="GRAPHQL_MALFORMED_RESPONSE",
        )
    return task_uuid


def _normalize_linear_issue_result(response: dict[str, Any]) -> dict[str, Any]:
    payload = extract_graphql_payload(response, "createLinearIssueFromTask", tool_name=_CREATE_LINEAR_ISSUE_TOOL_NAME)
    task = payload.get("task") if isinstance(payload, dict) else None
    issue = task.get("linearIssue") if isinstance(task, dict) else None
    required_fields = ("id", "identifier", "url", "teamId", "teamKey")
    missing_fields = [
        field_name
        for field_name in required_fields
        if not isinstance(issue, dict) or not isinstance(issue.get(field_name), str) or not issue.get(field_name)
    ]
    if missing_fields:
        raise ToolError(
            "Linear issue creation did not return issue ID, key, URL, and team metadata",
            tool_name=_CREATE_LINEAR_ISSUE_TOOL_NAME,
            details={
                "syncly_task_created": True,
                "missing_fields": missing_fields,
            },
            is_retryable=False,
            error_type="GRAPHQL_MALFORMED_RESPONSE",
        )

    return {
        "creation_status": "created",
        "linear_issue_id": issue["id"],
        "linear_issue_key": issue["identifier"],
        "linear_issue_url": issue["url"],
        "linear_issue_title": issue.get("title"),
        "linear_team": {
            "id": issue["teamId"],
            "key": issue["teamKey"],
            "name": issue.get("teamName"),
        },
    }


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


CREATE_LINEAR_ISSUE_FROM_TASK_MUTATION = """
mutation CreateLinearIssueFromTask($input: CreateLinearIssueFromTaskInput!) {
  createLinearIssueFromTask(input: $input) {
    task {
      uuid
      name
      linearIssue {
        id
        identifier
        title
        url
        teamId
        teamKey
        teamName
        syncedAt
      }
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


def _extract_task_mutation_payload(
    data: object,
    *,
    mutation_key: str,
    tool_name: str,
) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ToolError(
            "Task mutation response is malformed.",
            tool_name=tool_name,
            error_type="GRAPHQL_RESPONSE_ERROR",
            is_retryable=True,
        )
    mutation_payload = data.get(mutation_key)
    if not isinstance(mutation_payload, dict):
        raise ToolError(
            f"Task mutation response is missing {mutation_key} payload.",
            tool_name=tool_name,
            error_type="GRAPHQL_RESPONSE_ERROR",
            is_retryable=True,
        )
    task = mutation_payload.get("task")
    if not isinstance(task, dict):
        raise ToolError(
            "Task mutation response is missing task payload.",
            tool_name=tool_name,
            error_type="GRAPHQL_RESPONSE_ERROR",
            is_retryable=True,
        )
    return task


def _completed_at(task: dict[str, Any], *, tool_name: str) -> str | None:
    if "completedAt" not in task:
        raise ToolError(
            "Task payload is missing completedAt.",
            tool_name=tool_name,
            error_type="GRAPHQL_RESPONSE_ERROR",
            is_retryable=True,
        )
    completed_at = task["completedAt"]
    if completed_at is not None and not isinstance(completed_at, str):
        raise ToolError(
            "Task payload has malformed completedAt.",
            tool_name=tool_name,
            error_type="GRAPHQL_RESPONSE_ERROR",
            is_retryable=True,
        )
    return completed_at


def _completion_result(task: dict[str, Any], *, tool_name: str) -> dict[str, Any]:
    completed_at = _completed_at(task, tool_name=tool_name)
    return {"task": task, "completed": completed_at is not None, "completedAt": completed_at}


@depends_on_client("graphql")
@tool(
    agent=["MainAgent"],
    name="create_task",
    label="Create Task",
    description=(
        "Create a new task in Syncly with optional details like description, due date, "
        "and assignees. Returns the created task object with uuid, name, completedAt, and other fields."
    ),
    tags=["tasks", "create", "graphql"],
    group="Tasks",
    icon="plus",
    require_approval=True,
)
async def create_task(
    name: TaskName,
    description: TaskDescription | None = None,
    due_at: TaskDate | None = None,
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
        description: Task description or details.
        due_at: Due date in ISO 8601 (e.g. "2026-04-01T09:00:00Z").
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
    description = _optional_text(
        description,
        field_name="description",
        tool_name=tool_name,
        max_chars=MAX_TASK_DESCRIPTION_CHARS,
    )
    due_at = _optional_unpadded_text(due_at, field_name="due_at", tool_name=tool_name, max_chars=MAX_TASK_DATE_CHARS)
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
        "order": DEFAULT_TASK_ORDER,
        "name": name,
        "source": DEFAULT_TASK_SOURCE,
        "priority": priority,
    }
    if description is not None:
        input_payload["description"] = description
    if due_at is not None:
        # Syncly GraphQL still uses camelCase input fields; only the public tool parameter is snake_case.
        input_payload["dueAt"] = due_at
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
    agent=["MainAgent"],
    name=_CREATE_LINEAR_ISSUE_TOOL_NAME,
    label="Create Linear Issue",
    description=(
        "Create a review-ready Linear issue from a focused title and description. "
        "This tool first creates a Syncly staging task, then sends it through Syncly's "
        "configured Linear integration so the server chooses the default Linear destination. "
        "It records source/context metadata from supplied source fields and bound agent context. "
        "Do not use this to choose Linear teams, projects, statuses, sprints, or labels."
    ),
    tags=["tasks", "linear", "create", "graphql"],
    group="Tasks",
    icon="plus",
    require_approval=True,
)
async def create_linear_issue(
    title: TaskName,
    description: TaskDescription,
    source_url: LinearIssueSourceUrl | None = None,
    related_entity_type: LinearRelatedEntityType | None = None,
    related_entity_id: TaskId | None = None,
) -> dict[str, Any]:
    """
    Create a Linear issue for human triage through Syncly's Linear integration.

    Args:
        title: Concise Linear issue title.
        description: Specific task details for the human reviewer.
        source_url: Optional URL that explains where the task came from.
        related_entity_type: Optional related Syncly entity type. Use together with related_entity_id.
        related_entity_id: Optional related entity identifier. Use together with related_entity_type.

    Returns:
        dict: Structured Linear issue creation status with issue ID, key, URL, and Syncly task UUID.
    """
    tool_name = _CREATE_LINEAR_ISSUE_TOOL_NAME
    title = _require_text(title, field_name="title", tool_name=tool_name, max_chars=MAX_TASK_NAME_CHARS)
    description = _require_text(
        description,
        field_name="description",
        tool_name=tool_name,
        max_chars=MAX_TASK_DESCRIPTION_CHARS,
    )
    source_url = _validate_source_url(source_url, tool_name=tool_name)
    originating_agent = _resolve_originating_agent(tool_name=tool_name)
    related_entity_type, related_entity_id = _validate_linear_related_entity_pair(
        related_entity_type,
        related_entity_id,
        tool_name=tool_name,
    )
    task_description = _build_linear_issue_task_description(
        description,
        source_url=source_url,
        originating_agent=originating_agent,
        related_entity_type=related_entity_type,
        related_entity_id=related_entity_id,
    )

    new_task_input: dict[str, Any] = {
        "order": 0,
        "name": title,
        "source": "syncly",
        "description": task_description,
        "priority": "medium",
        "sourceRecord": _build_linear_issue_source_record(
            source_url=source_url,
            originating_agent=originating_agent,
            related_entity_type=related_entity_type,
            related_entity_id=related_entity_id,
        ),
    }

    # The existing API exports Linear issues from an already-created Syncly task.
    # Once the task UUID is handed off, the API owns Linear claim/reconciliation.
    try:
        new_task_response = await execute_graphql(
            "NewTask",
            NEW_TASK_MUTATION,
            {"input": new_task_input},
            tool_name=tool_name,
        )
    except ToolError as error:
        _raise_linear_issue_graphql_error("new_task", error)
    except Exception as error:  # noqa: BLE001 - rewrap external GraphQL boundary failures with tool/stage context.
        _raise_linear_issue_unexpected_error("new_task", error)

    syncly_task_uuid = _extract_created_task_uuid(new_task_response)
    logger.info(
        "Created Syncly staging task for Linear issue",
        event="tasks.create_linear_issue.new_task_complete",
        data={
            "tool": tool_name,
            "syncly_task_created": True,
        },
    )

    try:
        linear_issue_response = await execute_graphql(
            "CreateLinearIssueFromTask",
            CREATE_LINEAR_ISSUE_FROM_TASK_MUTATION,
            {"input": {"uuid": syncly_task_uuid}},
            tool_name=tool_name,
        )
    except ToolError as error:
        _raise_linear_issue_graphql_error("linear_issue", error, syncly_task_uuid=syncly_task_uuid)
    except Exception as error:  # noqa: BLE001 - rewrap external GraphQL boundary failures with tool/stage context.
        _raise_linear_issue_unexpected_error("linear_issue", error, syncly_task_uuid=syncly_task_uuid)

    result = _normalize_linear_issue_result(linear_issue_response)
    logger.info(
        "Created Linear issue from agent task",
        event="tasks.create_linear_issue.complete",
        data={
            "tool": tool_name,
            "linear_issue_id": result["linear_issue_id"],
            "linear_issue_key": result["linear_issue_key"],
            "linear_team_key": result["linear_team"]["key"],
        },
    )
    return result


@depends_on_client("graphql")
@tool(
    agent="TasksAgent",
    name="get_task",
    label="Get Task",
    description=(
        "Get detailed information about a specific task by UUID when it is visible in the current user's "
        "Syncly Tasks page scope. Returns the task with uuid, name, completedAt, dueAt, assignees, linked "
        "records, and meeting."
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
        "description, due date, or assignees. Only provided fields are changed. Returns the final mutation's task "
        "payload plus applied_fields; call get_task afterward if you need a full canonical task snapshot."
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
    due_at: TaskDate | None = None,
    priority: TaskPriority | None = None,
    assignee_user_ids: TaskAssigneeIds | None = None,
) -> dict[str, Any]:
    """
    Update task fields. Calls the appropriate specific mutation(s) based on which fields are provided.

    Args:
        uuid: Task UUID.
        name: New task name.
        description: New task description.
        due_at: New due date in ISO 8601.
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
    due_at = _optional_unpadded_text(due_at, field_name="due_at", tool_name=tool_name, max_chars=MAX_TASK_DATE_CHARS)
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

    updates: list[tuple[str, str, str, str, dict[str, Any]]] = []
    if name is not None:
        updates.append(
            (
                "name",
                "ChangeTaskName",
                "changeTaskName",
                CHANGE_TASK_NAME_MUTATION,
                {"input": {"uuid": uuid, "name": name}},
            )
        )
    if description is not None:
        updates.append(
            (
                "description",
                "ChangeTaskDescription",
                "changeTaskDescription",
                CHANGE_TASK_DESCRIPTION_MUTATION,
                {"input": {"uuid": uuid, "description": description}},
            )
        )
    if due_at is not None:
        # field_name is for public partial-update reporting; GraphQL variables keep the API's dueAt wire key.
        updates.append(
            (
                "due_at",
                "SetDueDateTask",
                "setDueDateTask",
                SET_DUE_DATE_TASK_MUTATION,
                {"input": {"uuid": uuid, "dueAt": due_at}},
            )
        )
    if priority is not None:
        updates.append(
            (
                "priority",
                "ChangeTaskPriority",
                "changeTaskPriority",
                CHANGE_TASK_PRIORITY_MUTATION,
                {"input": {"uuid": uuid, "priority": priority}},
            )
        )
    if assignee_user_ids is not None:
        updates.append(
            (
                "assignee_user_ids",
                "ChangeAssignees",
                "changeAssignees",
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

    applied_fields: list[str] = []
    task: dict[str, Any] | None = None
    for field_name, operation_name, mutation_key, mutation, variables in updates:
        try:
            data = await execute_graphql(operation_name, mutation, variables, tool_name=tool_name)
        except Exception as exc:
            if applied_fields:
                raise ToolError(
                    message=(
                        f"Task update failed while applying {field_name}; already applied: {', '.join(applied_fields)}."
                    ),
                    tool_name=tool_name,
                    details={
                        "uuid": uuid,
                        "applied_fields": applied_fields,
                        "failed_field": field_name,
                        "task": task,
                    },
                    is_retryable=False,
                    error_type="PARTIAL_UPDATE_ERROR",
                ) from exc
            raise
        task = _extract_task_mutation_payload(data, mutation_key=mutation_key, tool_name=tool_name)
        applied_fields.append(field_name)

    assert task is not None
    return {"task": task, "applied_fields": applied_fields}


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
    name="set_task_completion",
    label="Set Task Completion",
    description=(
        "Set completion status for a task visible in the current user's Syncly Tasks page scope. Be sure to keep "
        "this up to date as you work through tasks. Only close out a task when the work is fully done. Returns the "
        "updated task, completed boolean, and resulting completedAt, which is null when the task is incomplete."
    ),
    tags=["tasks", "update", "graphql"],
    group="Tasks",
    icon="check_circle",
    require_approval=True,
)
async def set_task_completion(uuid: TaskId, completed: bool) -> dict[str, Any]:
    """
    Set task completion state idempotently.

    If the task already has the requested completion state, no write mutation
    is sent. Otherwise the current Syncly GraphQL toggle mutation is called
    once to move the task into the requested state. The backend currently
    exposes a toggle mutation rather than a conditional set mutation, so this
    tool validates the post-mutation state and reports a retryable mismatch if
    a concurrent writer changes the task between lookup and mutation.
    """
    tool_name = "set_task_completion"
    uuid = _require_id(uuid, field_name="uuid", tool_name=tool_name)

    task = await _require_visible_task(uuid, tool_name=tool_name)
    completed_at = _completed_at(task, tool_name=tool_name)
    is_completed = completed_at is not None
    if is_completed == completed:
        return _completion_result(task, tool_name=tool_name)

    data = await execute_graphql(
        "ToggleTask",
        TOGGLE_TASK_MUTATION,
        {"input": {"uuid": uuid}},
        tool_name=tool_name,
    )
    task = _extract_task_mutation_payload(data, mutation_key="toggleTask", tool_name=tool_name)
    completed_at = _completed_at(task, tool_name=tool_name)
    actual_completed = completed_at is not None
    if actual_completed != completed:
        raise ToolError(
            "Task completion mutation returned unexpected completion state.",
            tool_name=tool_name,
            details={
                "uuid": uuid,
                "requested_completed": completed,
                "actual_completed": actual_completed,
                "completedAt": completed_at,
            },
            error_type="TASK_COMPLETION_STATE_MISMATCH",
            is_retryable=True,
        )
    return _completion_result(task, tool_name=tool_name)


@depends_on_client("graphql")
@tool(
    agent="TasksAgent",
    name="list_tasks",
    label="List Tasks",
    description=(
        "Retrieve tasks from Syncly. By default, returns the first page of tasks assigned to the current user. "
        "Use current_user_scope to choose assigned-only, created-only, or assigned-or-created. "
        "Use completed=false to filter for outstanding tasks. "
        "Returns paginated tasks. Each task has uuid, name, completedAt, dueAt, priority, and assignees."
    ),
    tags=["tasks", "list", "graphql"],
    group="Tasks",
    icon="queue_list",
)
async def list_tasks(
    completed: bool | None = None,
    current_user_scope: TaskUserScope = DEFAULT_TASK_LIST_SCOPE,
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
    limit: TaskLimit = DEFAULT_TASK_LIMIT,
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
        current_user_scope: Current-user assignment scope. Defaults to "assigned_to_me". Use "created_by_me" or
            "assigned_or_created_by_me" when the caller asks for tasks they created or the broader Tasks page scope.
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
        limit: Page size. Defaults to 25 and must be between 1 and 200.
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
