from __future__ import annotations

from unittest.mock import AsyncMock

from graphql import GraphQLSyntaxError
import pytest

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


@pytest.mark.asyncio
async def test_execute_graphql_passes_derived_idempotency_to_client(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Client:
        def __init__(self) -> None:
            self.execute = AsyncMock(return_value={"ok": True})

    client = _Client()
    monkeypatch.setattr(graphql_helper, "get_graphql_client", AsyncMock(return_value=client))
    monkeypatch.setattr(graphql_helper, "get_bearer_token", lambda: "token")

    await execute_graphql("CreateTask", "mutation CreateTask { createTask { uuid } }", tool_name="task_tool")
    await execute_graphql("Ping", "query Ping { ping }", tool_name="ping_tool")

    assert client.execute.await_args_list[0].kwargs["idempotent"] is False
    assert client.execute.await_args_list[1].kwargs["idempotent"] is True
