from __future__ import annotations

from datetime import datetime, timezone
import sys
from typing import Any

import pytest

from config.settings import MAIN_AGENT_NAME
from framework.context.tool_context import set_conversation_id, set_conversation_metadata
from framework.models.enums import ExecutionType
import framework.prompts  # noqa: F401 — trigger content discovery
from framework.prompts.block_registry import (
    PromptBlockEmpty,
    SkipPromptBlockCache,
    prompt_block_name_context,
    prompt_block_registry,
)
from framework.prompts.tasks_overview_snapshot import TASKS_OVERVIEW_SNAPSHOT_METADATA_KEY
from framework.services.graphql_client import GraphQLClientError
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

tasks = sys.modules["_prompts.tasks_overview"]

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

_TASKS_OVERVIEW_GUIDANCE = (
    "  These task counts were captured when this chat started. "
    "They do not include tasks created or completed later in the conversation. "
    "If current task status matters, use the task tools."
)


@pytest.fixture(autouse=True)
def _bind_block_name_context(monkeypatch: pytest.MonkeyPatch) -> object:
    """Mirror ``_run_builder_timed`` by binding the block name contextvar.

    The pipeline auto-detects the wrap tag from the contextvar that the
    registry sets around builder invocations. Tests call ``tasks.render()``
    directly, so the fixture establishes the same binding.
    """
    monkeypatch.setattr(tasks, "get_user_id", lambda: canonical_test_user_id("user-1"))
    with prompt_block_name_context("tasks_overview"):
        yield


def _stub_execute_graphql(
    monkeypatch: pytest.MonkeyPatch,
    *,
    outstanding_total: int | BaseException,
    overdue_total: int | BaseException,
    captured: dict[str, list[dict[str, Any]]] | None = None,
) -> None:
    """Patch the single aliased GraphQL task-count request."""

    async def fake_execute(
        operation_name: str,
        query: str,
        variables: dict[str, Any] | None = None,
        *,
        tool_name: str = "",
        timeout: float = 30.0,
        max_attempts: int | None = None,
    ) -> dict[str, Any]:
        if captured is not None:
            captured.setdefault("calls", []).append(
                {
                    "operation_name": operation_name,
                    "query": query,
                    "variables": variables,
                    "tool_name": tool_name,
                    "timeout": timeout,
                    "max_attempts": max_attempts,
                }
            )
        if isinstance(outstanding_total, BaseException):
            raise outstanding_total
        if isinstance(overdue_total, BaseException):
            raise overdue_total
        return {
            "outstanding": {"pagination": {"total": outstanding_total}},
            "overdue": {"pagination": {"total": overdue_total}},
        }

    monkeypatch.setattr(tasks, "execute_graphql", fake_execute)


async def test_render_returns_wrapped_counts_when_both_succeed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, list[dict[str, Any]]] = {}
    _stub_execute_graphql(monkeypatch, outstanding_total=7, overdue_total=2, captured=captured)

    body = await tasks.render()

    assert (
        body == f"<tasks_overview>\n{_TASKS_OVERVIEW_GUIDANCE}\n  Outstanding tasks: 7\n"
        "  Overdue tasks: 2\n</tasks_overview>"
    )
    assert len(captured["calls"]) == 1
    assert {call["tool_name"] for call in captured["calls"]} == {"tasks_overview"}
    assert {call["operation_name"] for call in captured["calls"]} == {"TasksOverview"}
    assert captured["calls"][0]["timeout"] == tasks._TASKS_OVERVIEW_GRAPHQL_TIMEOUT_SEC
    assert captured["calls"][0]["max_attempts"] == tasks._TASKS_OVERVIEW_GRAPHQL_MAX_ATTEMPTS
    variables = captured["calls"][0]["variables"] or {}
    assert variables["outstandingQuery"]["assignees"] == [canonical_test_user_id("user-1")]
    assert variables["outstandingQuery"]["limit"] == 1
    assert "createdBy" not in variables["outstandingQuery"]


async def test_render_omits_overdue_line_when_overdue_is_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_execute_graphql(monkeypatch, outstanding_total=4, overdue_total=0)

    body = await tasks.render()

    assert body == f"<tasks_overview>\n{_TASKS_OVERVIEW_GUIDANCE}\n  Outstanding tasks: 4\n</tasks_overview>"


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

    assert len(captured["calls"]) == 1
    assert captured["calls"][0]["variables"] == {
        "outstandingQuery": {
            "completed": False,
            "offset": 0,
            "limit": 1,
            "assignees": [canonical_test_user_id("user-1")],
        },
        "overdueQuery": {
            "completed": False,
            "offset": 0,
            "limit": 1,
            "assignees": [canonical_test_user_id("user-1")],
            "dueAt": "2026-03-31T22:29:50.000Z",
            "dueAtOperator": "before",
        },
    }


async def test_render_raises_prompt_block_empty_without_user_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tasks, "get_user_id", lambda: None)
    _stub_execute_graphql(monkeypatch, outstanding_total=4, overdue_total=1)

    with pytest.raises(PromptBlockEmpty):
        await tasks.render()


async def test_render_raises_skip_cache_with_empty_body_when_combined_query_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_execute_graphql(
        monkeypatch,
        outstanding_total=4,
        overdue_total=GraphQLClientError("graphql temporarily unavailable", attempts=3),
    )

    with pytest.raises(SkipPromptBlockCache) as exc_info:
        await tasks.render()

    assert exc_info.value.content == ""


async def test_render_raises_skip_cache_with_empty_body_on_malformed_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_execute(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"outstanding": {"pagination": {"total": "4"}}, "overdue": {"pagination": {"total": 1}}}

    monkeypatch.setattr(tasks, "execute_graphql", fake_execute)

    with pytest.raises(SkipPromptBlockCache) as exc_info:
        await tasks.render()

    assert exc_info.value.content == ""


async def test_tasks_overview_uses_single_aliased_query() -> None:
    assert "outstanding: tasks" in tasks._TASKS_OVERVIEW_QUERY
    assert "overdue: tasks" in tasks._TASKS_OVERVIEW_QUERY


async def test_tasks_overview_cache_is_scoped_to_conversation() -> None:
    reg = prompt_block_registry.get_block("tasks_overview")
    assert reg is not None
    assert reg.scope_key is not None
    assert reg.ttl == 3600
    try:
        set_conversation_id("conv-start")
        assert reg.scope_key() == "conv-start"
    finally:
        set_conversation_id(None)


async def test_render_reuses_stored_conversation_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    stored = f"<tasks_overview>\n{_TASKS_OVERVIEW_GUIDANCE}\n  Outstanding tasks: 3\n</tasks_overview>"
    set_conversation_metadata({TASKS_OVERVIEW_SNAPSHOT_METADATA_KEY: stored})

    async def fail_execute(*_args: object, **_kwargs: object) -> dict[str, Any]:
        raise AssertionError("stored snapshot should avoid live task count query")

    monkeypatch.setattr(tasks, "execute_graphql", fail_execute)
    try:
        assert await tasks.render() == stored
    finally:
        set_conversation_metadata(None)


async def test_tasks_overview_registry_build_reuses_stored_conversation_start_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_full_context_fixture(bearer_token=None, tenant_id="tenant-a", user_id=canonical_test_user_id("user-1"))
    set_conversation_id("conv-start")
    prompt_block_registry.invalidate_block_cache("tasks_overview", tenant_id="tenant-a")
    counts = iter((7, 8))

    async def fake_execute(
        operation_name: str,
        query: str,
        variables: dict[str, Any] | None = None,
        *,
        tool_name: str = "",
        timeout: float = 30.0,
        max_attempts: int | None = None,
    ) -> dict[str, Any]:
        outstanding = next(counts)
        return {
            "outstanding": {"pagination": {"total": outstanding}},
            "overdue": {"pagination": {"total": 0}},
        }

    monkeypatch.setattr(tasks, "execute_graphql", fake_execute)
    try:
        first = await prompt_block_registry.build_blocks(
            MAIN_AGENT_NAME, role=ExecutionType.AGENT, names=["tasks_overview"]
        )
        prompt_block_registry.invalidate_block_cache("tasks_overview", tenant_id="tenant-a")
        set_conversation_metadata({TASKS_OVERVIEW_SNAPSHOT_METADATA_KEY: first["tasks_overview"]})
        second = await prompt_block_registry.build_blocks(
            MAIN_AGENT_NAME, role=ExecutionType.AGENT, names=["tasks_overview"]
        )
    finally:
        prompt_block_registry.invalidate_block_cache("tasks_overview", tenant_id="tenant-a")
        set_conversation_id(None)
        set_conversation_metadata(None)

    assert first == second
    assert (
        first["tasks_overview"]
        == f"<tasks_overview>\n{_TASKS_OVERVIEW_GUIDANCE}\n  Outstanding tasks: 7\n</tasks_overview>"
    )
