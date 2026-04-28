from datetime import datetime, timezone
import sys

import pytest

import framework.prompts  # noqa: F401 — trigger content discovery
from framework.prompts.block_registry import SkipPromptBlockCache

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


async def test_render_raises_skip_cache_with_degraded_content_on_overdue_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_get_task_count(completed: bool, overdue: bool = False) -> int:
        assert completed is False
        if overdue:
            raise RuntimeError("graphql temporarily unavailable")
        return 4

    monkeypatch.setattr(tasks, "_get_task_count", fake_get_task_count)

    with pytest.raises(SkipPromptBlockCache) as exc_info:
        await tasks.render()

    assert exc_info.value.reason == "tasks_overview dependency failure"
    assert exc_info.value.content == "<tasks_overview>\n  outstanding: 4\n</tasks_overview>"


async def test_render_raises_skip_cache_with_empty_content_on_outstanding_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_get_task_count(completed: bool, overdue: bool = False) -> int:
        assert completed is False
        if not overdue:
            raise RuntimeError("graphql temporarily unavailable")
        return 1

    monkeypatch.setattr(tasks, "_get_task_count", fake_get_task_count)

    with pytest.raises(SkipPromptBlockCache) as exc_info:
        await tasks.render()

    assert exc_info.value.reason == "tasks_overview dependency failure"
    assert exc_info.value.content == ""
