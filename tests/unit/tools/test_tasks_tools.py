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
    assert list_schema["properties"]["limit"]["maximum"] == tasks_tools.MAX_TASK_LIMIT
    assert set(list_schema["properties"]["current_user_scope"]["enum"]) == set(tasks_tools.ALLOWED_TASK_USER_SCOPES)
    assert "assignee_user_ids" not in list_schema["properties"]
    assert "created_by_user_ids" not in list_schema["properties"]
    task_uuid_schema = _schema_branch(list_schema, "task_uuids", "array")
    assert task_uuid_schema["minItems"] == 1
    assert task_uuid_schema["maxItems"] == tasks_tools.MAX_TASK_UUID_FILTERS

    create_schema = tasks_tools.create_task.get().input_schema_openai
    assert create_schema["properties"]["name"]["maxLength"] == tasks_tools.MAX_TASK_NAME_CHARS

    toggle_tool = tasks_tools.toggle_task.get()
    assert "Only close out a task when the work is fully done" in toggle_tool.description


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
            "createdBy": ["user-1"],
            "uuids": ["task-1", "task-2"],
            "sorting": {"field": "priority", "order": "asc"},
        }
    }


@pytest.mark.asyncio
async def test_list_tasks_defaults_to_current_user_assigned_or_created_scope(monkeypatch):
    captured = _stub_execute_graphql(
        monkeypatch,
        {"tasks": {"data": [], "pagination": {"total": 0, "offset": 0, "limit": 50}}},
    )
    monkeypatch.setattr(tasks_tools, "get_user_id", lambda: "user-1")

    await tasks_tools.list_tasks(completed=False)

    assert captured["variables"] == {
        "query": {
            "offset": 0,
            "limit": 50,
            "completed": False,
            "assignees": ["user-1"],
            "createdBy": ["user-1"],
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
        {"tasks": {"data": [], "pagination": {"total": 0, "offset": 0, "limit": 50}}},
    )
    monkeypatch.setattr(tasks_tools, "get_user_id", lambda: "user-1")

    await tasks_tools.list_tasks(current_user_scope=scope)

    assert captured["variables"] == {
        "query": {
            "offset": 0,
            "limit": 50,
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

    with pytest.raises(ToolError, match="source must be one of"):
        await tasks_tools.create_task(name="Follow up", source="external")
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
        await tasks_tools.create_task(name="Follow up", dueAt=" 2026-05-22 ")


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
@pytest.mark.parametrize("tool_name", ["update_task", "toggle_task", "delete_task"])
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
        elif tool_name == "toggle_task":
            await tasks_tools.toggle_task("task-1")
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
@pytest.mark.parametrize("tool_name", ["update_task", "toggle_task", "delete_task"])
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
        elif tool_name == "toggle_task":
            await tasks_tools.toggle_task("task-1")
        else:
            await tasks_tools.delete_task("task-1")

    assert exc_info.value.error_type == "GRAPHQL_RESPONSE_ERROR"


@pytest.mark.asyncio
async def test_update_task_reports_partial_side_effects(monkeypatch):
    calls: list[str] = []

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        calls.append(operation_name)
        if operation_name == "TaskLookup":
            return {"tasks": {"data": [{"uuid": "task-1"}]}}
        if operation_name == "ChangeAssignees":
            raise RuntimeError("upstream failed")
        return {"ok": operation_name}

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
    }
