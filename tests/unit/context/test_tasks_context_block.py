from datetime import datetime, timezone
import sys

import pytest

import framework.prompts  # noqa: F401 — trigger content discovery

tasks = sys.modules["_prompts.tasks_overview"]

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


async def test_get_task_count_uses_query_payload_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    async def fake_execute_graphql(
        operation_name: str,
        query: str,
        variables: dict[str, object],
        tool_name: str,
    ) -> dict[str, object]:
        captured["operation_name"] = operation_name
        captured["query"] = query
        captured["variables"] = variables
        captured["tool_name"] = tool_name
        return {"tasks": {"pagination": {"total": 7}}}

    monkeypatch.setattr(tasks, "execute_graphql", fake_execute_graphql)

    result = await tasks._get_task_count(completed=False)

    assert result == 7
    assert captured["operation_name"] == "TasksQuery"
    assert captured["query"] == tasks._TASKS_COUNT_QUERY
    assert captured["tool_name"] == "tasks_overview"
    assert captured["variables"] == {"query": {"completed": False, "offset": 0}}


async def test_get_task_count_overdue_uses_before_operator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}
    fixed_now = datetime(2026, 3, 31, 22, 29, 50, tzinfo=timezone.utc)

    class FixedDatetime:
        @staticmethod
        def now(tz: timezone) -> datetime:
            assert tz is timezone.utc
            return fixed_now

    async def fake_execute_graphql(
        operation_name: str,  # noqa: ARG001
        query: str,  # noqa: ARG001
        variables: dict[str, object],
        tool_name: str,  # noqa: ARG001
    ) -> dict[str, object]:
        captured["variables"] = variables
        return {"tasks": {"pagination": {"total": 3}}}

    monkeypatch.setattr(tasks, "datetime", FixedDatetime)
    monkeypatch.setattr(tasks, "execute_graphql", fake_execute_graphql)

    result = await tasks._get_task_count(completed=False, overdue=True)

    assert result == 3
    assert captured["variables"] == {
        "query": {
            "completed": False,
            "offset": 0,
            "dueAt": "2026-03-31T22:29:50.000Z",
            "dueAtOperator": "before",
        }
    }
