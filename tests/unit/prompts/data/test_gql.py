"""Unit tests for the GraphQL pipeline source."""

from __future__ import annotations

from typing import Any

import pytest

from framework.prompts.data import gql
from framework.prompts.data.sources import graphql as graphql_module

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


async def test_gql_extracts_dotted_path(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_execute(
        operation_name: str,  # noqa: ARG001
        query: str,  # noqa: ARG001
        variables: dict[str, Any] | None = None,  # noqa: ARG001
        *,
        tool_name: str = "",  # noqa: ARG001
    ) -> dict[str, Any]:
        return {"tasks": {"pagination": {"total": 12}}}

    monkeypatch.setattr(graphql_module, "execute_graphql", fake_execute)

    result = await gql(
        "query Q { tasks { pagination { total } } }",
        operation_name="Q",
        path="tasks.pagination.total",
    )
    assert result == 12


async def test_gql_returns_full_response_when_path_is_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {"tasks": {"items": [1, 2, 3]}}

    async def fake_execute(
        operation_name: str,  # noqa: ARG001
        query: str,  # noqa: ARG001
        variables: dict[str, Any] | None = None,  # noqa: ARG001
        *,
        tool_name: str = "",  # noqa: ARG001
    ) -> dict[str, Any]:
        return payload

    monkeypatch.setattr(graphql_module, "execute_graphql", fake_execute)

    result = await gql("query Q { tasks { items } }", operation_name="Q")
    assert result == payload


async def test_gql_missing_path_segment_raises_key_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_execute(
        operation_name: str,  # noqa: ARG001
        query: str,  # noqa: ARG001
        variables: dict[str, Any] | None = None,  # noqa: ARG001
        *,
        tool_name: str = "",  # noqa: ARG001
    ) -> dict[str, Any]:
        return {"tasks": {}}

    monkeypatch.setattr(graphql_module, "execute_graphql", fake_execute)

    with pytest.raises(KeyError, match="tasks.pagination.total"):
        await gql(
            "query Q { tasks { pagination { total } } }",
            operation_name="Q",
            path="tasks.pagination.total",
        )


async def test_gql_passes_variables_and_tool_name_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    async def fake_execute(
        operation_name: str,
        query: str,
        variables: dict[str, Any] | None = None,
        *,
        tool_name: str = "",
    ) -> dict[str, Any]:
        captured["operation_name"] = operation_name
        captured["query"] = query
        captured["variables"] = variables
        captured["tool_name"] = tool_name
        return {"value": 1}

    monkeypatch.setattr(graphql_module, "execute_graphql", fake_execute)

    await gql(
        "query Q { value }",
        operation_name="Q",
        variables={"limit": 10},
        tool_name="my_block",
        path="value",
    )

    assert captured == {
        "operation_name": "Q",
        "query": "query Q { value }",
        "variables": {"limit": 10},
        "tool_name": "my_block",
    }


async def test_gql_default_tool_name_is_prompt_block(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    async def fake_execute(
        operation_name: str,  # noqa: ARG001
        query: str,  # noqa: ARG001
        variables: dict[str, Any] | None = None,  # noqa: ARG001
        *,
        tool_name: str = "",
    ) -> dict[str, Any]:
        captured["tool_name"] = tool_name
        return {}

    monkeypatch.setattr(graphql_module, "execute_graphql", fake_execute)

    await gql("query Q { x }", operation_name="Q")
    assert captured["tool_name"] == "prompt_block"
