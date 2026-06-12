from __future__ import annotations

from datetime import datetime, timezone
import sys
from typing import Any

import pytest

import framework.prompts  # noqa: F401 — trigger content discovery
from framework.prompts.block_registry import (
    PromptBlockEmpty,
    SkipPromptBlockCache,
    prompt_block_name_context,
)
from framework.prompts.data.sources import graphql as graphql_module

tasks = sys.modules["_prompts.tasks_overview"]

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def _bind_block_name_context(monkeypatch: pytest.MonkeyPatch) -> object:
    """Mirror ``_run_builder_timed`` by binding the block name contextvar.

    The pipeline auto-detects the wrap tag from the contextvar that the
    registry sets around builder invocations. Tests call ``tasks.render()``
    directly, so the fixture establishes the same binding.
    """
    monkeypatch.setattr(tasks, "get_user_id", lambda: "user-1")
    with prompt_block_name_context("tasks_overview"):
        yield


def _stub_execute_graphql(
    monkeypatch: pytest.MonkeyPatch,
    *,
    outstanding_total: int | BaseException,
    overdue_total: int | BaseException,
    captured: dict[str, list[dict[str, Any]]] | None = None,
) -> None:
    """Patch ``execute_graphql`` with a sequenced stub matching the two pipeline calls.

    The pipeline issues two GraphQL calls per render — an outstanding count
    (no ``dueAt``) and an overdue count (with ``dueAtOperator: "before"``).
    The stub picks the right return based on the variables, which keeps the
    test resilient to ``asyncio.gather`` ordering.
    """

    async def fake_execute(
        operation_name: str,
        query: str,
        variables: dict[str, Any] | None = None,
        *,
        tool_name: str = "",
    ) -> dict[str, Any]:
        if captured is not None:
            captured.setdefault("calls", []).append(
                {
                    "operation_name": operation_name,
                    "query": query,
                    "variables": variables,
                    "tool_name": tool_name,
                }
            )
        is_overdue = (variables or {}).get("query", {}).get("dueAtOperator") == "before"
        result = overdue_total if is_overdue else outstanding_total
        if isinstance(result, BaseException):
            raise result
        return {"tasks": {"pagination": {"total": result}}}

    monkeypatch.setattr(graphql_module, "execute_graphql", fake_execute)


async def test_render_returns_wrapped_counts_when_both_succeed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, list[dict[str, Any]]] = {}
    _stub_execute_graphql(monkeypatch, outstanding_total=7, overdue_total=2, captured=captured)

    body = await tasks.render()

    assert body == "<tasks_overview>\n  outstanding: 7\n  overdue: 2\n</tasks_overview>"
    assert {call["tool_name"] for call in captured["calls"]} == {"tasks_overview"}
    assert {call["operation_name"] for call in captured["calls"]} == {"TasksQuery"}
    assert all(
        (call["variables"] or {}).get("query", {}).get("assignees") == ["user-1"]
        and (call["variables"] or {}).get("query", {}).get("createdBy") == ["user-1"]
        and (call["variables"] or {}).get("query", {}).get("limit") == 1
        for call in captured["calls"]
    )


async def test_render_omits_overdue_line_when_overdue_is_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_execute_graphql(monkeypatch, outstanding_total=4, overdue_total=0)

    body = await tasks.render()

    assert body == "<tasks_overview>\n  outstanding: 4\n</tasks_overview>"


async def test_render_raises_prompt_block_empty_when_outstanding_is_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_execute_graphql(monkeypatch, outstanding_total=0, overdue_total=0)

    with pytest.raises(PromptBlockEmpty):
        await tasks.render()


async def test_overdue_query_uses_before_operator(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, list[dict[str, Any]]] = {}
    fixed_now = datetime(2026, 3, 31, 22, 29, 50, tzinfo=timezone.utc)

    class FixedDatetime:
        @staticmethod
        def now(tz: timezone) -> datetime:
            assert tz is timezone.utc
            return fixed_now

    monkeypatch.setattr(tasks, "datetime", FixedDatetime)
    _stub_execute_graphql(monkeypatch, outstanding_total=2, overdue_total=1, captured=captured)

    await tasks.render()

    overdue_calls = [
        call
        for call in captured["calls"]
        if (call["variables"] or {}).get("query", {}).get("dueAtOperator") == "before"
    ]
    assert len(overdue_calls) == 1
    assert overdue_calls[0]["variables"] == {
        "query": {
            "completed": False,
            "offset": 0,
            "limit": 1,
            "assignees": ["user-1"],
            "createdBy": ["user-1"],
            "dueAt": "2026-03-31T22:29:50.000Z",
            "dueAtOperator": "before",
        }
    }


async def test_render_raises_prompt_block_empty_without_user_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tasks, "get_user_id", lambda: None)
    _stub_execute_graphql(monkeypatch, outstanding_total=4, overdue_total=1)

    with pytest.raises(PromptBlockEmpty):
        await tasks.render()


async def test_render_raises_skip_cache_with_degraded_body_on_overdue_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_execute_graphql(
        monkeypatch,
        outstanding_total=4,
        overdue_total=RuntimeError("graphql temporarily unavailable"),
    )

    with pytest.raises(SkipPromptBlockCache) as exc_info:
        await tasks.render()

    # Overdue source failed: degraded body shows only outstanding; not cached.
    assert exc_info.value.content == "<tasks_overview>\n  outstanding: 4\n</tasks_overview>"


async def test_render_raises_skip_cache_with_empty_body_on_outstanding_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_execute_graphql(
        monkeypatch,
        outstanding_total=RuntimeError("graphql temporarily unavailable"),
        overdue_total=1,
    )

    with pytest.raises(SkipPromptBlockCache) as exc_info:
        await tasks.render()

    # Outstanding source failed: skip_when triggers (None is falsy), empty body.
    assert exc_info.value.content == ""


async def test_tasks_overview_uses_pipeline_scaffold() -> None:
    """The block is implemented via the pipeline scaffold."""
    from framework.prompts.data import gql, pipeline

    assert tasks.pipeline is pipeline
    assert tasks.gql is gql
