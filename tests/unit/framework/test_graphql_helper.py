from __future__ import annotations

from inspect import signature
from unittest.mock import AsyncMock

from graphql import GraphQLSyntaxError
import pytest

from framework.services.graphql_client import GraphQLClient
from framework.utils import graphql_helper
from framework.utils.graphql_helper import _is_idempotent_graphql_document, execute_graphql

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("document", "expected"),
    [
        ("query Ping { ping }", True),
        ("mutation CreateTask { createTask { uuid } }", False),
        (
            """
            query First {
                task(id: "mutation CreateTask { hidden }") { uuid }
            }

            mutation Second {
                createTask { uuid }
            }
            """,
            False,
        ),
        (
            '''
            # mutation Hidden { skipped }
            query First($mutation: String) {
                note(text: """mutation Hidden { skipped }""")
                mutation
            }
            ''',
            True,
        ),
        ("query mutation { ping }", True),
        (
            """
            fragment TaskFields on Task { uuid }
            query First { task { ...TaskFields } }
            """,
            True,
        ),
        ("subscription WatchTasks { taskUpdated { uuid } }", False),
        ("fragment TaskFields on Task { uuid }", False),
    ],
)
def test_graphql_idempotency_detection_uses_top_level_operations(document: str, expected: bool) -> None:
    assert _is_idempotent_graphql_document(document) is expected


def test_graphql_idempotency_detection_raises_on_invalid_document() -> None:
    with pytest.raises(GraphQLSyntaxError):
        _is_idempotent_graphql_document("query Broken {")


def test_graphql_client_execute_accepts_internal_auth_flag() -> None:
    assert "prefer_internal_auth" in signature(GraphQLClient.execute).parameters


@pytest.mark.asyncio
async def test_execute_graphql_passes_derived_idempotency_to_client(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Client:
        def __init__(self) -> None:
            self.execute = AsyncMock(return_value={"ok": True})

    client = _Client()
    monkeypatch.setattr(graphql_helper, "get_graphql_client", AsyncMock(return_value=client))
    monkeypatch.setattr(graphql_helper, "get_bearer_token", lambda: "token")

    await execute_graphql(
        "CreateTask",
        "mutation CreateTask { createTask { uuid } }",
        tool_name="task_tool",
        timeout=12.5,
        max_attempts=1,
    )
    await execute_graphql("Ping", "query Ping { ping }", tool_name="ping_tool")

    assert client.execute.await_args_list[0].kwargs["idempotent"] is False
    assert client.execute.await_args_list[0].kwargs["timeout"] == 12.5
    assert client.execute.await_args_list[0].kwargs["max_attempts"] == 1
    assert client.execute.await_args_list[1].kwargs["idempotent"] is True
    assert client.execute.await_args_list[1].kwargs["timeout"] == 30.0
    assert client.execute.await_args_list[1].kwargs["max_attempts"] is None


@pytest.mark.asyncio
async def test_execute_graphql_honors_explicit_idempotent_override(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Client:
        def __init__(self) -> None:
            self.execute = AsyncMock(return_value={"ok": True})

    client = _Client()
    monkeypatch.setattr(graphql_helper, "get_graphql_client", AsyncMock(return_value=client))
    monkeypatch.setattr(graphql_helper, "get_bearer_token", lambda: "token")

    await execute_graphql(
        "CreateLinearIssue",
        "mutation CreateLinearIssue { createLinearIssue(input: {}) { id } }",
        tool_name="create_linear_issue",
        idempotent=True,
    )

    assert client.execute.await_args.kwargs["idempotent"] is True


@pytest.mark.asyncio
async def test_execute_graphql_forwards_internal_auth_preference(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Client:
        def __init__(self) -> None:
            self.execute = AsyncMock(return_value={"ok": True})

    client = _Client()
    monkeypatch.setattr(graphql_helper, "get_graphql_client", AsyncMock(return_value=client))
    monkeypatch.setattr(graphql_helper, "get_bearer_token", lambda: "token")

    await execute_graphql(
        "InternalMutation",
        "mutation InternalMutation { internalMutation { ok } }",
        tool_name="internal_tool",
        prefer_internal_auth=True,
    )

    assert client.execute.await_args.kwargs["prefer_internal_auth"] is True
