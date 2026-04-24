import pytest

from tools.tasks import tasks_tools


@pytest.mark.asyncio
async def test_list_tasks_forwards_pagination_sorting_and_uuid_filter(monkeypatch):
    captured: dict = {}

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        captured["operation_name"] = operation_name
        captured["query"] = query
        captured["variables"] = variables
        captured["kwargs"] = kwargs
        return {"tasks": {"data": [], "pagination": {"total": 0, "offset": 5, "limit": 200}}}

    monkeypatch.setattr(tasks_tools, "execute_graphql", fake_execute_graphql)

    result = await tasks_tools.list_tasks(
        completed=False,
        task_uuids=["task-1", "task-2"],
        sort_field="priority",
        sort_order="asc",
        offset=5,
        limit=500,
    )

    assert result["tasks"]["pagination"]["limit"] == 200
    assert captured["operation_name"] == "TasksQuery"
    assert captured["kwargs"]["tool_name"] == "list_tasks"
    assert captured["variables"] == {
        "query": {
            "offset": 5,
            "limit": 200,
            "completed": False,
            "uuids": ["task-1", "task-2"],
            "sorting": {"field": "priority", "order": "asc"},
        }
    }
