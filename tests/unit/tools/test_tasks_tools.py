import pytest

from framework.exceptions import ToolError
from tools.tasks import tasks_tools


def _schema_branch(schema: dict, field_name: str, schema_type: str) -> dict:
    field = schema["properties"][field_name]
    if field.get("type") == schema_type:
        return field
    for branch in field.get("anyOf", []):
        if isinstance(branch, dict) and branch.get("type") == schema_type:
            return branch
    raise AssertionError(f"No {schema_type} schema branch found for {field_name}: {field}")


def _capture_log_calls(monkeypatch: pytest.MonkeyPatch, level: str) -> list[dict]:
    log_calls: list[dict] = []
    monkeypatch.setattr(
        tasks_tools.logger,
        level,
        lambda message, **kwargs: log_calls.append({"message": message, **kwargs}),
    )
    return log_calls


def _stub_execute_graphql(monkeypatch, payload: object) -> dict:
    captured: dict = {}

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        captured["operation_name"] = operation_name
        captured["query"] = query
        captured["variables"] = variables
        captured["kwargs"] = kwargs
        return payload

    monkeypatch.setattr(tasks_tools, "execute_graphql", fake_execute_graphql)
    return captured


def test_task_tool_schemas_expose_bounds() -> None:
    list_schema = tasks_tools.list_tasks.get().input_schema_openai
    assert list_schema["properties"]["offset"]["minimum"] == 0
    assert list_schema["properties"]["limit"]["default"] == tasks_tools.DEFAULT_TASK_LIMIT
    assert list_schema["properties"]["limit"]["maximum"] == tasks_tools.MAX_TASK_LIMIT
    assert list_schema["properties"]["current_user_scope"]["default"] == tasks_tools.DEFAULT_TASK_LIST_SCOPE
    assert set(list_schema["properties"]["current_user_scope"]["enum"]) == set(tasks_tools.ALLOWED_TASK_USER_SCOPES)
    assert "assignee_user_ids" not in list_schema["properties"]
    assert "created_by_user_ids" not in list_schema["properties"]
    task_uuid_schema = _schema_branch(list_schema, "task_uuids", "array")
    assert task_uuid_schema["minItems"] == 1
    assert task_uuid_schema["maxItems"] == tasks_tools.MAX_TASK_UUID_FILTERS

    create_schema = tasks_tools.create_task.get().input_schema_openai
    assert create_schema["properties"]["name"]["maxLength"] == tasks_tools.MAX_TASK_NAME_CHARS
    assert "due_at" in create_schema["properties"]
    assert "dueAt" not in create_schema["properties"]

    linear_schema = tasks_tools.create_linear_issue.get().input_schema_openai
    assert set(linear_schema["required"]) == {"title", "description"}
    assert linear_schema["properties"]["title"]["maxLength"] == tasks_tools.MAX_TASK_NAME_CHARS
    assert linear_schema["properties"]["description"]["maxLength"] == tasks_tools.MAX_TASK_DESCRIPTION_CHARS
    source_url_schema = _schema_branch(linear_schema, "source_url", "string")
    assert source_url_schema["maxLength"] == tasks_tools.MAX_LINEAR_ISSUE_SOURCE_URL_CHARS
    assert "team_id" not in linear_schema["properties"]
    assert "project_id" not in linear_schema["properties"]
    assert "status_id" not in linear_schema["properties"]
    assert "labels" not in linear_schema["properties"]
    assert "originating_agent" not in linear_schema["properties"]
    assert "originating_session" not in linear_schema["properties"]
    assert "root_call_id" not in linear_schema["properties"]
    assert "call_id" not in linear_schema["properties"]

    set_completion_tool = tasks_tools.set_task_completion.get()
    assert "Only close out a task when the work is fully done" in set_completion_tool.description
    assert set_completion_tool.input_schema_openai["properties"]["completed"]["type"] == "boolean"


@pytest.mark.asyncio
async def test_get_task_uses_current_user_tasks_page_scope(monkeypatch):
    captured = _stub_execute_graphql(
        monkeypatch,
        {"tasks": {"data": [{"uuid": "task-1", "name": "Visible task"}]}},
    )
    monkeypatch.setattr(tasks_tools, "get_user_id", lambda: "user-1")

    result = await tasks_tools.get_task("task-1")

    assert result == {"task": {"uuid": "task-1", "name": "Visible task"}}
    assert captured["operation_name"] == "TaskLookup"
    assert captured["kwargs"]["tool_name"] == "get_task"
    assert captured["variables"] == {
        "query": {
            "offset": 0,
            "limit": 1,
            "uuids": ["task-1"],
            "assignees": ["user-1"],
            "createdBy": ["user-1"],
        }
    }


@pytest.mark.asyncio
async def test_get_task_requires_user_context(monkeypatch):
    async def fake_execute_graphql(*args, **kwargs):
        raise AssertionError("GraphQL should not run without current user context")

    monkeypatch.setattr(tasks_tools, "execute_graphql", fake_execute_graphql)
    monkeypatch.setattr(tasks_tools, "get_user_id", lambda: None)

    with pytest.raises(ToolError, match="Current user context"):
        await tasks_tools.get_task("task-1")


@pytest.mark.asyncio
async def test_get_task_rejects_not_visible_task(monkeypatch):
    _stub_execute_graphql(monkeypatch, {"tasks": {"data": []}})
    monkeypatch.setattr(tasks_tools, "get_user_id", lambda: "user-1")

    with pytest.raises(ToolError) as exc_info:
        await tasks_tools.get_task("task-1")

    assert exc_info.value.error_type == "VALIDATION_ERROR"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        {},
        {"tasks": None},
        {"tasks": {"data": None}},
        {"tasks": {"data": [None]}},
    ],
)
async def test_get_task_rejects_malformed_lookup_response(monkeypatch, payload):
    _stub_execute_graphql(monkeypatch, payload)
    monkeypatch.setattr(tasks_tools, "get_user_id", lambda: "user-1")

    with pytest.raises(ToolError) as exc_info:
        await tasks_tools.get_task("task-1")

    assert exc_info.value.error_type == "GRAPHQL_RESPONSE_ERROR"


@pytest.mark.asyncio
async def test_list_tasks_forwards_pagination_sorting_and_uuid_filter(monkeypatch):
    captured = _stub_execute_graphql(
        monkeypatch,
        {"tasks": {"data": [], "pagination": {"total": 0, "offset": 5, "limit": 200}}},
    )
    monkeypatch.setattr(tasks_tools, "get_user_id", lambda: "user-1")

    result = await tasks_tools.list_tasks(
        completed=False,
        task_uuids=["task-1", "task-2"],
        sort_field="priority",
        sort_order="asc",
        offset=5,
        limit=200,
    )

    assert result["tasks"]["pagination"]["limit"] == 200
    assert captured["operation_name"] == "TasksQuery"
    assert captured["kwargs"]["tool_name"] == "list_tasks"
    assert captured["variables"] == {
        "query": {
            "offset": 5,
            "limit": 200,
            "completed": False,
            "assignees": ["user-1"],
            "uuids": ["task-1", "task-2"],
            "sorting": {"field": "priority", "order": "asc"},
        }
    }


@pytest.mark.asyncio
async def test_list_tasks_defaults_to_current_user_assigned_scope(monkeypatch):
    captured = _stub_execute_graphql(
        monkeypatch,
        {"tasks": {"data": [], "pagination": {"total": 0, "offset": 0, "limit": tasks_tools.DEFAULT_TASK_LIMIT}}},
    )
    monkeypatch.setattr(tasks_tools, "get_user_id", lambda: "user-1")

    await tasks_tools.list_tasks(completed=False)

    assert captured["variables"] == {
        "query": {
            "offset": 0,
            "limit": tasks_tools.DEFAULT_TASK_LIMIT,
            "completed": False,
            "assignees": ["user-1"],
        }
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scope", "expected_filter"),
    [
        ("assigned_to_me", {"assignees": ["user-1"]}),
        ("created_by_me", {"createdBy": ["user-1"]}),
    ],
)
async def test_list_tasks_supports_current_user_scope_variants(monkeypatch, scope, expected_filter):
    captured = _stub_execute_graphql(
        monkeypatch,
        {"tasks": {"data": [], "pagination": {"total": 0, "offset": 0, "limit": tasks_tools.DEFAULT_TASK_LIMIT}}},
    )
    monkeypatch.setattr(tasks_tools, "get_user_id", lambda: "user-1")

    await tasks_tools.list_tasks(current_user_scope=scope)

    assert captured["variables"] == {
        "query": {
            "offset": 0,
            "limit": tasks_tools.DEFAULT_TASK_LIMIT,
            **expected_filter,
        }
    }


@pytest.mark.asyncio
async def test_list_tasks_requires_user_context_for_current_user_scope(monkeypatch):
    async def fake_execute_graphql(*args, **kwargs):
        raise AssertionError("GraphQL should not run without current user context")

    monkeypatch.setattr(tasks_tools, "execute_graphql", fake_execute_graphql)
    monkeypatch.setattr(tasks_tools, "get_user_id", lambda: None)

    with pytest.raises(ToolError, match="Current user context"):
        await tasks_tools.list_tasks()


@pytest.mark.asyncio
async def test_list_tasks_rejects_invalid_pagination_before_graphql(monkeypatch):
    async def fake_execute_graphql(*args, **kwargs):
        raise AssertionError("GraphQL should not run for invalid pagination")

    monkeypatch.setattr(tasks_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="limit must be"):
        await tasks_tools.list_tasks(limit=500)
    with pytest.raises(ToolError, match="offset must be"):
        await tasks_tools.list_tasks(offset=-1)


@pytest.mark.asyncio
async def test_list_tasks_validates_due_date_filter_combinations(monkeypatch):
    async def fake_execute_graphql(*args, **kwargs):
        raise AssertionError("GraphQL should not run for invalid due date filters")

    monkeypatch.setattr(tasks_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="due_at is required"):
        await tasks_tools.list_tasks(due_at_operator="before")
    with pytest.raises(ToolError, match="due_at_end is required"):
        await tasks_tools.list_tasks(due_at="2026-05-22", due_at_operator="between")
    with pytest.raises(ToolError, match="due_at_end can only"):
        await tasks_tools.list_tasks(due_at="2026-05-22", due_at_end="2026-05-23", due_at_operator="on")
    with pytest.raises(ToolError, match="due_at_operator must be one of"):
        await tasks_tools.list_tasks(due_at="2026-05-22", due_at_operator="during")


@pytest.mark.asyncio
async def test_list_tasks_rejects_invalid_runtime_enums_before_graphql(monkeypatch):
    async def fake_execute_graphql(*args, **kwargs):
        raise AssertionError("GraphQL should not run for invalid enum-like values")

    monkeypatch.setattr(tasks_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="completed must be"):
        await tasks_tools.list_tasks(completed="false")
    with pytest.raises(ToolError, match="sort_field must be one of"):
        await tasks_tools.list_tasks(sort_field="owner")
    with pytest.raises(ToolError, match="sort_order must be one of"):
        await tasks_tools.list_tasks(sort_order="up")


@pytest.mark.asyncio
async def test_create_task_requires_record_type_and_uuid_together(monkeypatch):
    async def fake_execute_graphql(*args, **kwargs):
        raise AssertionError("GraphQL should not run for invalid record pair")

    monkeypatch.setattr(tasks_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="record_type and record_uuid"):
        await tasks_tools.create_task(name="Follow up", record_type="Account")
    with pytest.raises(ToolError, match="record_type must be one of"):
        await tasks_tools.create_task(name="Follow up", record_type="Deal", record_uuid="record-1")


@pytest.mark.asyncio
async def test_create_task_rejects_invalid_runtime_enums_before_graphql(monkeypatch):
    async def fake_execute_graphql(*args, **kwargs):
        raise AssertionError("GraphQL should not run for invalid enum-like values")

    monkeypatch.setattr(tasks_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="priority must be one of"):
        await tasks_tools.create_task(name="Follow up", priority="urgent")
    with pytest.raises(ToolError, match="is_agenda must be"):
        await tasks_tools.create_task(name="Follow up", is_agenda="yes")


@pytest.mark.asyncio
async def test_create_task_rejects_duplicate_assignee_ids_before_graphql(monkeypatch):
    async def fake_execute_graphql(*args, **kwargs):
        raise AssertionError("GraphQL should not run for duplicate assignees")

    monkeypatch.setattr(tasks_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="duplicate ID"):
        await tasks_tools.create_task(name="Follow up", assignee_user_ids=["user-1", "user-1"])
    with pytest.raises(ToolError, match="surrounding whitespace"):
        await tasks_tools.create_task(name="Follow up", assignee_user_ids=[" user-1 "])


@pytest.mark.asyncio
async def test_create_task_rejects_blank_or_padded_optional_values_before_graphql(monkeypatch):
    async def fake_execute_graphql(*args, **kwargs):
        raise AssertionError("GraphQL should not run for invalid optional values")

    monkeypatch.setattr(tasks_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="description is required"):
        await tasks_tools.create_task(name="Follow up", description="   ")
    with pytest.raises(ToolError, match="surrounding whitespace"):
        await tasks_tools.create_task(name="Follow up", due_at=" 2026-05-22 ")


@pytest.mark.asyncio
async def test_task_due_at_flow_uses_due_at_public_parameter(monkeypatch):
    calls: list[dict] = []

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        calls.append(
            {
                "operation_name": operation_name,
                "query": query,
                "variables": variables,
                "kwargs": kwargs,
            }
        )
        if operation_name == "NewTask":
            return {"newTask": {"task": {"uuid": "task-1", "dueAt": variables["input"]["dueAt"]}}}
        if operation_name == "TasksQuery":
            return {
                "tasks": {
                    "data": [{"uuid": "task-1", "dueAt": variables["query"]["dueAt"]}],
                    "pagination": {"total": 1, "offset": 0, "limit": tasks_tools.DEFAULT_TASK_LIMIT},
                }
            }
        if operation_name == "TaskLookup":
            return {"tasks": {"data": [{"uuid": "task-1"}]}}
        if operation_name == "SetDueDateTask":
            return {"setDueDateTask": {"task": {"uuid": "task-1", "dueAt": variables["input"]["dueAt"]}}}
        raise AssertionError(f"unexpected operation {operation_name}")

    monkeypatch.setattr(tasks_tools, "execute_graphql", fake_execute_graphql)
    monkeypatch.setattr(tasks_tools, "get_user_id", lambda: "user-1")

    await tasks_tools.create_task(name="Follow up", due_at="2026-05-22T10:00:00Z")
    await tasks_tools.list_tasks(due_at="2026-05-22T10:00:00Z")
    await tasks_tools.update_task(uuid="task-1", due_at="2026-05-23T10:00:00Z")

    assert [call["operation_name"] for call in calls] == ["NewTask", "TasksQuery", "TaskLookup", "SetDueDateTask"]
    assert calls[0]["variables"]["input"]["dueAt"] == "2026-05-22T10:00:00Z"
    assert calls[1]["variables"]["query"]["dueAt"] == "2026-05-22T10:00:00Z"
    assert calls[3]["variables"]["input"]["dueAt"] == "2026-05-23T10:00:00Z"


@pytest.mark.asyncio
async def test_create_linear_issue_creates_task_then_exports_to_linear(monkeypatch):
    calls: list[dict] = []

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        calls.append(
            {
                "operation_name": operation_name,
                "query": query,
                "variables": variables,
                "kwargs": kwargs,
            }
        )
        if operation_name == "NewTask":
            return {"newTask": {"task": {"uuid": "task-1"}}}
        if operation_name == "CreateLinearIssueFromTask":
            return {
                "createLinearIssueFromTask": {
                    "task": {
                        "uuid": "task-1",
                        "linearIssue": {
                            "id": "linear-issue-1",
                            "identifier": "SYNC-123",
                            "title": "Investigate risk",
                            "url": "https://linear.app/syncly/issue/SYNC-123/investigate-risk",
                            "teamId": "team-1",
                            "teamKey": "SYNC",
                            "teamName": "Syncly",
                        },
                    }
                }
            }
        raise AssertionError(f"unexpected operation {operation_name}")

    monkeypatch.setattr(tasks_tools, "execute_graphql", fake_execute_graphql)
    monkeypatch.setattr(tasks_tools, "get_agent_name", lambda: "MainAgent")
    log_calls = _capture_log_calls(monkeypatch, "info")

    result = await tasks_tools.create_linear_issue(
        title="Investigate risk",
        description="Customer activity dropped sharply.",
        source_url="https://syncly.example/accounts/acme",
        related_entity_type="Account",
        related_entity_id="account-1",
    )

    assert result == {
        "creation_status": "created",
        "linear_issue_id": "linear-issue-1",
        "linear_issue_key": "SYNC-123",
        "linear_issue_url": "https://linear.app/syncly/issue/SYNC-123/investigate-risk",
        "linear_issue_title": "Investigate risk",
        "linear_team": {
            "id": "team-1",
            "key": "SYNC",
            "name": "Syncly",
        },
    }
    assert [call["operation_name"] for call in calls] == ["NewTask", "CreateLinearIssueFromTask"]
    assert calls[0]["kwargs"]["tool_name"] == "create_linear_issue"
    assert calls[1]["kwargs"]["tool_name"] == "create_linear_issue"
    new_task_input = calls[0]["variables"]["input"]
    assert new_task_input["name"] == "Investigate risk"
    assert new_task_input["source"] == "syncly"
    assert new_task_input["priority"] == "medium"
    assert "Source URL: https://syncly.example/accounts/acme" in new_task_input["description"]
    assert new_task_input["sourceRecord"] == {
        "origin": "agent_tool",
        "tool": "create_linear_issue",
        "sourceUrl": "https://syncly.example/accounts/acme",
        "originatingAgent": "MainAgent",
        "relatedEntity": {"type": "Account", "id": "account-1"},
    }
    assert "Originating session" not in new_task_input["description"]
    assert "originatingSession" not in new_task_input["sourceRecord"]
    assert "teamId" not in new_task_input
    assert "projectId" not in new_task_input
    assert "statusId" not in new_task_input
    assert calls[1]["variables"] == {"input": {"uuid": "task-1"}}
    assert log_calls == [
        {
            "message": "Created Syncly staging task for Linear issue",
            "event": "tasks.create_linear_issue.new_task_complete",
            "data": {
                "tool": "create_linear_issue",
                "syncly_task_created": True,
            },
        },
        {
            "message": "Created Linear issue from agent task",
            "event": "tasks.create_linear_issue.complete",
            "data": {
                "tool": "create_linear_issue",
                "linear_issue_id": "linear-issue-1",
                "linear_issue_key": "SYNC-123",
                "linear_team_key": "SYNC",
            },
        },
    ]


@pytest.mark.asyncio
async def test_create_linear_issue_rejects_invalid_inputs_before_graphql(monkeypatch):
    async def fake_execute_graphql(*args, **kwargs):
        raise AssertionError("GraphQL should not run for invalid Linear issue input")

    monkeypatch.setattr(tasks_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="title is required"):
        await tasks_tools.create_linear_issue(title="   ", description="Details")
    with pytest.raises(ToolError, match="description is required"):
        await tasks_tools.create_linear_issue(title="Title", description="")
    with pytest.raises(ToolError, match="absolute http or https URL"):
        await tasks_tools.create_linear_issue(title="Title", description="Details", source_url="ftp://example.com")
    monkeypatch.setattr(tasks_tools, "get_agent_name", lambda: " MainAgent ")
    with pytest.raises(ToolError, match="surrounding whitespace"):
        await tasks_tools.create_linear_issue(title="Title", description="Details")
    monkeypatch.setattr(tasks_tools, "get_agent_name", lambda: None)
    with pytest.raises(ToolError, match="related_entity_type and related_entity_id"):
        await tasks_tools.create_linear_issue(title="Title", description="Details", related_entity_type="Account")
    with pytest.raises(ToolError, match="related_entity_type must be one of"):
        await tasks_tools.create_linear_issue(
            title="Title",
            description="Details",
            related_entity_type="Workspace",
            related_entity_id="workspace-1",
        )


@pytest.mark.asyncio
async def test_create_linear_issue_wraps_new_task_failure(monkeypatch):
    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        if operation_name == "NewTask":
            raise ToolError(
                "GraphQL responded with errors: Task creation failed.",
                tool_name="graphql_client",
                details={},
                is_retryable=False,
                error_type="GRAPHQL_ERRORS",
            )
        raise AssertionError(f"unexpected operation {operation_name}")

    monkeypatch.setattr(tasks_tools, "execute_graphql", fake_execute_graphql)
    log_calls = _capture_log_calls(monkeypatch, "warning")

    with pytest.raises(ToolError) as exc_info:
        await tasks_tools.create_linear_issue(title="Title", description="Details")

    error = exc_info.value
    assert error.tool_name == "create_linear_issue"
    assert error.error_type == "GRAPHQL_ERRORS"
    assert error.is_retryable is False
    assert "Unable to create the Syncly staging task" in error.message
    assert error.details["stage"] == "new_task"
    assert "syncly_task_uuid" not in error.details
    assert "syncly_task_created" not in error.details
    assert error.details["upstream_tool"] == "graphql_client"
    assert error.details["upstream_details"] == {}
    assert log_calls == [
        {
            "message": "Linear issue tool GraphQL stage failed",
            "event": "tasks.create_linear_issue.graphql_error",
            "data": {
                "stage": "new_task",
                "upstream_tool": "graphql_client",
                "upstream_error_type": "GRAPHQL_ERRORS",
                "retryable": False,
                "message": "GraphQL responded with errors: Task creation failed.",
            },
        }
    ]


@pytest.mark.asyncio
async def test_create_linear_issue_wraps_unexpected_new_task_failure(monkeypatch):
    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        if operation_name == "NewTask":
            raise RuntimeError("request failed with token=abc123")
        raise AssertionError(f"unexpected operation {operation_name}")

    monkeypatch.setattr(tasks_tools, "execute_graphql", fake_execute_graphql)
    log_calls = _capture_log_calls(monkeypatch, "warning")

    with pytest.raises(ToolError) as exc_info:
        await tasks_tools.create_linear_issue(title="Title", description="Details")

    error = exc_info.value
    assert error.tool_name == "create_linear_issue"
    assert error.error_type == "UNEXPECTED_ERROR"
    assert "Unable to create the Syncly staging task" in error.message
    assert "token=[REDACTED]" in error.message
    assert error.details == {
        "stage": "new_task",
        "upstream_error_type": "RuntimeError",
    }
    assert log_calls == [
        {
            "message": "Linear issue tool unexpected stage failed",
            "event": "tasks.create_linear_issue.unexpected_error",
            "data": {
                "stage": "new_task",
                "upstream_error_type": "RuntimeError",
                "error": "request failed with token=[REDACTED]",
            },
        }
    ]


@pytest.mark.asyncio
async def test_create_linear_issue_wraps_linear_export_failure(monkeypatch):
    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        if operation_name == "NewTask":
            return {"newTask": {"task": {"uuid": "task-1"}}}
        if operation_name == "CreateLinearIssueFromTask":
            raise ToolError(
                "GraphQL responded with errors: Linear is not connected.",
                tool_name="graphql_client",
                details={"errors": [{"message": "Linear is not connected."}]},
                is_retryable=False,
                error_type="GRAPHQL_ERRORS",
            )
        raise AssertionError(f"unexpected operation {operation_name}")

    monkeypatch.setattr(tasks_tools, "execute_graphql", fake_execute_graphql)
    info_log_calls = _capture_log_calls(monkeypatch, "info")
    warning_log_calls = _capture_log_calls(monkeypatch, "warning")

    with pytest.raises(ToolError) as exc_info:
        await tasks_tools.create_linear_issue(title="Title", description="Details")

    error = exc_info.value
    assert error.tool_name == "create_linear_issue"
    assert error.error_type == "GRAPHQL_ERRORS"
    assert error.is_retryable is False
    assert "Unable to create the Linear issue" in error.message
    assert error.details["stage"] == "linear_issue"
    assert error.details["syncly_task_created"] is True
    assert "syncly_task_uuid" not in error.details
    assert error.details["upstream_tool"] == "graphql_client"
    assert info_log_calls == [
        {
            "message": "Created Syncly staging task for Linear issue",
            "event": "tasks.create_linear_issue.new_task_complete",
            "data": {
                "tool": "create_linear_issue",
                "syncly_task_created": True,
            },
        }
    ]
    assert warning_log_calls == [
        {
            "message": "Linear issue tool GraphQL stage failed",
            "event": "tasks.create_linear_issue.graphql_error",
            "data": {
                "stage": "linear_issue",
                "upstream_tool": "graphql_client",
                "upstream_error_type": "GRAPHQL_ERRORS",
                "retryable": False,
                "message": "GraphQL responded with errors: Linear is not connected.",
                "syncly_task_created": True,
                "syncly_task_uuid": "task-1",
            },
        }
    ]


@pytest.mark.asyncio
async def test_create_linear_issue_wraps_unexpected_linear_export_failure(monkeypatch):
    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        if operation_name == "NewTask":
            return {"newTask": {"task": {"uuid": "task-1"}}}
        if operation_name == "CreateLinearIssueFromTask":
            raise RuntimeError("Linear response decode failed")
        raise AssertionError(f"unexpected operation {operation_name}")

    monkeypatch.setattr(tasks_tools, "execute_graphql", fake_execute_graphql)
    log_calls = _capture_log_calls(monkeypatch, "warning")

    with pytest.raises(ToolError) as exc_info:
        await tasks_tools.create_linear_issue(title="Title", description="Details")

    error = exc_info.value
    assert error.tool_name == "create_linear_issue"
    assert error.error_type == "UNEXPECTED_ERROR"
    assert "Unable to create the Linear issue" in error.message
    assert error.details == {
        "stage": "linear_issue",
        "syncly_task_created": True,
        "upstream_error_type": "RuntimeError",
    }
    assert log_calls == [
        {
            "message": "Linear issue tool unexpected stage failed",
            "event": "tasks.create_linear_issue.unexpected_error",
            "data": {
                "stage": "linear_issue",
                "upstream_error_type": "RuntimeError",
                "error": "Linear response decode failed",
                "syncly_task_created": True,
                "syncly_task_uuid": "task-1",
            },
        }
    ]


@pytest.mark.asyncio
async def test_create_linear_issue_rejects_missing_linear_issue_in_response(monkeypatch):
    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        if operation_name == "NewTask":
            return {"newTask": {"task": {"uuid": "task-1"}}}
        if operation_name == "CreateLinearIssueFromTask":
            return {"createLinearIssueFromTask": {"task": {"uuid": "task-1", "linearIssue": None}}}
        raise AssertionError(f"unexpected operation {operation_name}")

    monkeypatch.setattr(tasks_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="did not return issue ID, key, URL, and team metadata") as exc_info:
        await tasks_tools.create_linear_issue(title="Title", description="Details")

    assert exc_info.value.error_type == "GRAPHQL_MALFORMED_RESPONSE"
    assert exc_info.value.details == {
        "syncly_task_created": True,
        "missing_fields": ["id", "identifier", "url", "teamId", "teamKey"],
    }


@pytest.mark.asyncio
async def test_create_linear_issue_rejects_missing_linear_team_in_response(monkeypatch):
    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        if operation_name == "NewTask":
            return {"newTask": {"task": {"uuid": "task-1"}}}
        if operation_name == "CreateLinearIssueFromTask":
            return {
                "createLinearIssueFromTask": {
                    "task": {
                        "uuid": "task-1",
                        "linearIssue": {
                            "id": "linear-issue-1",
                            "identifier": "SYNC-123",
                            "title": "Investigate risk",
                            "url": "https://linear.app/syncly/issue/SYNC-123/investigate-risk",
                            "teamId": None,
                            "teamKey": None,
                            "teamName": None,
                        },
                    }
                }
            }
        raise AssertionError(f"unexpected operation {operation_name}")

    monkeypatch.setattr(tasks_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="did not return issue ID, key, URL, and team metadata") as exc_info:
        await tasks_tools.create_linear_issue(title="Title", description="Details")

    assert exc_info.value.error_type == "GRAPHQL_MALFORMED_RESPONSE"
    assert exc_info.value.details == {
        "syncly_task_created": True,
        "missing_fields": ["teamId", "teamKey"],
    }


@pytest.mark.asyncio
async def test_list_tasks_rejects_empty_and_unclean_id_filters_before_graphql(monkeypatch):
    async def fake_execute_graphql(*args, **kwargs):
        raise AssertionError("GraphQL should not run for invalid ID filters")

    monkeypatch.setattr(tasks_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="at least one ID"):
        await tasks_tools.list_tasks(task_uuids=[])
    with pytest.raises(ToolError, match="surrounding whitespace"):
        await tasks_tools.list_tasks(task_uuids=[" task-1 "])
    with pytest.raises(ToolError, match="surrounding whitespace"):
        await tasks_tools.list_tasks(meeting_uuid=" meeting-1 ")


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["update_task", "set_task_completion", "delete_task"])
async def test_task_mutations_require_visible_task(monkeypatch, tool_name):
    captured: dict = {}

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        if operation_name == "TaskLookup":
            captured["variables"] = variables
            return {"tasks": {"data": []}}
        raise AssertionError("Mutation should not run for a task outside the current user's scope")

    monkeypatch.setattr(tasks_tools, "execute_graphql", fake_execute_graphql)
    monkeypatch.setattr(tasks_tools, "get_user_id", lambda: "user-1")

    with pytest.raises(ToolError, match="not visible") as exc_info:
        if tool_name == "update_task":
            await tasks_tools.update_task(uuid="task-1", name="Updated")
        elif tool_name == "set_task_completion":
            await tasks_tools.set_task_completion("task-1", completed=True)
        else:
            await tasks_tools.delete_task("task-1")

    assert exc_info.value.error_type == "VALIDATION_ERROR"
    assert captured["variables"] == {
        "query": {
            "offset": 0,
            "limit": 1,
            "uuids": ["task-1"],
            "assignees": ["user-1"],
            "createdBy": ["user-1"],
        }
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["update_task", "set_task_completion", "delete_task"])
async def test_task_mutations_reject_malformed_lookup_response(monkeypatch, tool_name):
    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        if operation_name == "TaskLookup":
            return {"tasks": {"data": [None]}}
        raise AssertionError("Mutation should not run after a malformed visibility lookup")

    monkeypatch.setattr(tasks_tools, "execute_graphql", fake_execute_graphql)
    monkeypatch.setattr(tasks_tools, "get_user_id", lambda: "user-1")

    with pytest.raises(ToolError) as exc_info:
        if tool_name == "update_task":
            await tasks_tools.update_task(uuid="task-1", name="Updated")
        elif tool_name == "set_task_completion":
            await tasks_tools.set_task_completion("task-1", completed=True)
        else:
            await tasks_tools.delete_task("task-1")

    assert exc_info.value.error_type == "GRAPHQL_RESPONSE_ERROR"


@pytest.mark.asyncio
async def test_update_task_returns_single_final_task_payload(monkeypatch):
    calls: list[str] = []

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        calls.append(operation_name)
        if operation_name == "TaskLookup":
            return {"tasks": {"data": [{"uuid": "task-1"}]}}
        payload_key_by_operation = {
            "ChangeTaskName": "changeTaskName",
            "ChangeTaskDescription": "changeTaskDescription",
            "SetDueDateTask": "setDueDateTask",
            "ChangeTaskPriority": "changeTaskPriority",
        }
        payload_key = payload_key_by_operation[operation_name]
        return {payload_key: {"task": {"uuid": "task-1", "lastOperation": operation_name}}}

    monkeypatch.setattr(tasks_tools, "execute_graphql", fake_execute_graphql)
    monkeypatch.setattr(tasks_tools, "get_user_id", lambda: "user-1")

    result = await tasks_tools.update_task(
        uuid="task-1",
        name="Updated",
        description="Details",
        due_at="2026-07-05T14:00:00Z",
        priority="high",
    )

    assert calls == ["TaskLookup", "ChangeTaskName", "ChangeTaskDescription", "SetDueDateTask", "ChangeTaskPriority"]
    assert result == {
        "task": {"uuid": "task-1", "lastOperation": "ChangeTaskPriority"},
        "applied_fields": ["name", "description", "due_at", "priority"],
    }
    assert "updates" not in result


@pytest.mark.asyncio
async def test_update_task_returns_applied_fields_for_subset_update(monkeypatch):
    calls: list[str] = []

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        calls.append(operation_name)
        if operation_name == "TaskLookup":
            return {"tasks": {"data": [{"uuid": "task-1"}]}}
        if operation_name == "ChangeTaskName":
            return {"changeTaskName": {"task": {"uuid": "task-1", "name": variables["input"]["name"]}}}
        raise AssertionError(f"Unexpected operation: {operation_name}")

    monkeypatch.setattr(tasks_tools, "execute_graphql", fake_execute_graphql)
    monkeypatch.setattr(tasks_tools, "get_user_id", lambda: "user-1")

    result = await tasks_tools.update_task(uuid="task-1", name="Updated")

    assert calls == ["TaskLookup", "ChangeTaskName"]
    assert result == {
        "task": {"uuid": "task-1", "name": "Updated"},
        "applied_fields": ["name"],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("requested_completed", "completed_at"),
    [
        (True, "2026-07-05T14:00:00Z"),
        (False, None),
    ],
)
async def test_set_task_completion_is_idempotent_when_state_already_matches(
    monkeypatch,
    requested_completed,
    completed_at,
):
    calls: list[str] = []
    task = {"uuid": "task-1", "completedAt": completed_at}

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        calls.append(operation_name)
        if operation_name == "TaskLookup":
            return {"tasks": {"data": [task]}}
        raise AssertionError("Completion mutation should not run when task already has requested state")

    monkeypatch.setattr(tasks_tools, "execute_graphql", fake_execute_graphql)
    monkeypatch.setattr(tasks_tools, "get_user_id", lambda: "user-1")

    first_result = await tasks_tools.set_task_completion("task-1", completed=requested_completed)
    second_result = await tasks_tools.set_task_completion("task-1", completed=requested_completed)

    assert calls == ["TaskLookup", "TaskLookup"]
    assert first_result == {"task": task, "completed": requested_completed, "completedAt": completed_at}
    assert second_result == {"task": task, "completed": requested_completed, "completedAt": completed_at}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("initial_completed_at", "requested_completed", "result_completed_at"),
    [
        (None, True, "2026-07-05T14:00:00Z"),
        ("2026-07-05T14:00:00Z", False, None),
    ],
)
async def test_set_task_completion_toggles_once_when_state_differs(
    monkeypatch,
    initial_completed_at,
    requested_completed,
    result_completed_at,
):
    calls: list[str] = []

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        calls.append(operation_name)
        if operation_name == "TaskLookup":
            return {"tasks": {"data": [{"uuid": "task-1", "completedAt": initial_completed_at}]}}
        if operation_name == "ToggleTask":
            return {"toggleTask": {"task": {"uuid": "task-1", "completedAt": result_completed_at}}}
        raise AssertionError(f"Unexpected operation: {operation_name}")

    monkeypatch.setattr(tasks_tools, "execute_graphql", fake_execute_graphql)
    monkeypatch.setattr(tasks_tools, "get_user_id", lambda: "user-1")

    result = await tasks_tools.set_task_completion("task-1", completed=requested_completed)

    assert calls == ["TaskLookup", "ToggleTask"]
    assert result == {
        "task": {"uuid": "task-1", "completedAt": result_completed_at},
        "completed": requested_completed,
        "completedAt": result_completed_at,
    }


@pytest.mark.asyncio
async def test_set_task_completion_rejects_post_mutation_state_mismatch(monkeypatch):
    calls: list[str] = []

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        calls.append(operation_name)
        if operation_name == "TaskLookup":
            return {"tasks": {"data": [{"uuid": "task-1", "completedAt": None}]}}
        if operation_name == "ToggleTask":
            return {"toggleTask": {"task": {"uuid": "task-1", "completedAt": None}}}
        raise AssertionError(f"Unexpected operation: {operation_name}")

    monkeypatch.setattr(tasks_tools, "execute_graphql", fake_execute_graphql)
    monkeypatch.setattr(tasks_tools, "get_user_id", lambda: "user-1")

    with pytest.raises(ToolError) as exc_info:
        await tasks_tools.set_task_completion("task-1", completed=True)

    assert calls == ["TaskLookup", "ToggleTask"]
    assert exc_info.value.error_type == "TASK_COMPLETION_STATE_MISMATCH"
    assert exc_info.value.details == {
        "uuid": "task-1",
        "requested_completed": True,
        "actual_completed": False,
        "completedAt": None,
    }


@pytest.mark.asyncio
async def test_update_task_reports_partial_side_effects(monkeypatch):
    calls: list[str] = []

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        calls.append(operation_name)
        if operation_name == "TaskLookup":
            return {"tasks": {"data": [{"uuid": "task-1"}]}}
        if operation_name == "ChangeAssignees":
            raise RuntimeError("upstream failed")
        return {"changeTaskName": {"task": {"uuid": "task-1", "name": "Updated"}}}

    monkeypatch.setattr(tasks_tools, "execute_graphql", fake_execute_graphql)
    monkeypatch.setattr(tasks_tools, "get_user_id", lambda: "user-1")

    with pytest.raises(ToolError) as exc_info:
        await tasks_tools.update_task(
            uuid="task-1",
            name="Updated",
            assignee_user_ids=["user-1"],
        )

    assert calls == ["TaskLookup", "ChangeTaskName", "ChangeAssignees"]
    assert exc_info.value.error_type == "PARTIAL_UPDATE_ERROR"
    assert exc_info.value.details == {
        "uuid": "task-1",
        "applied_fields": ["name"],
        "failed_field": "assignee_user_ids",
        "task": {"uuid": "task-1", "name": "Updated"},
    }
