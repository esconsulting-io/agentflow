from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.exc import SQLAlchemyError

from framework.context.tool_context import clear_context, set_conversation_id
from framework.exceptions import ToolError
from framework.tools.runtime_context import build_tool_runtime_context
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tools.memory import memory_tools

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

TEST_MEMORY_ID = "123e4567-e89b-12d3-a456-426614174000"


async def _save_memory(*args, **kwargs):
    return await memory_tools.save_memory(
        *args,
        **kwargs,
        runtime=build_tool_runtime_context(call_id="call_save_memory"),
    )


@pytest.fixture(autouse=True)
def _set_user_context(monkeypatch):
    set_full_context_fixture(bearer_token=None, tenant_id="t", user_id=canonical_test_user_id("u1"))
    monkeypatch.setattr(
        memory_tools.SettingsService,
        "get_settings",
        AsyncMock(return_value={"capabilities": {"memoryEnabled": True}}),
    )
    monkeypatch.setattr(memory_tools, "list_core_memories", AsyncMock(return_value=[]))
    yield
    clear_context()


async def test_recall_memory_schema_exposes_query_bound():
    recall_schema = memory_tools.recall_memory.get().input_schema_openai
    assert recall_schema["properties"]["query"]["maxLength"] == memory_tools.MAX_MEMORY_QUERY_CHARS


async def test_forget_memory_deletes_one_memory_row():
    set_conversation_id("conv-forget")
    with (
        patch.object(memory_tools, "delete_memory", new=AsyncMock(return_value=True)) as mock,
        patch.object(memory_tools, "suppress_memory_creation") as suppress_mock,
    ):
        result = await memory_tools.forget_memory(TEST_MEMORY_ID)

    mock.assert_awaited_once_with(
        canonical_test_user_id("u1"),
        TEST_MEMORY_ID,
        requesting_agent_id=None,
        enforce_agent_scope=True,
    )
    suppress_mock.assert_called_once_with("conv-forget")
    assert result == "Memory forgotten."


async def test_forget_memory_without_user_context_raises_tool_error():
    clear_context()
    with (
        patch.object(memory_tools, "delete_memory", new_callable=AsyncMock) as mock,
        pytest.raises(ToolError, match="user_id"),
    ):
        await memory_tools.forget_memory(TEST_MEMORY_ID)

    mock.assert_not_awaited()


async def test_forget_memory_rejects_blank_memory_id_before_service():
    with (
        patch.object(memory_tools, "delete_memory", new_callable=AsyncMock) as mock,
        pytest.raises(ToolError, match="malformed memory id"),
    ):
        await memory_tools.forget_memory(" ")

    mock.assert_not_awaited()


@pytest.mark.parametrize("memory_id", [TEST_MEMORY_ID.upper(), TEST_MEMORY_ID.replace("-", "")])
async def test_forget_memory_rejects_noncanonical_memory_id_before_service(memory_id):
    with (
        patch.object(memory_tools, "delete_memory", new_callable=AsyncMock) as mock,
        pytest.raises(ToolError, match="malformed memory id"),
    ):
        await memory_tools.forget_memory(memory_id)

    mock.assert_not_awaited()


async def test_forget_memory_missing_row_raises_tool_error():
    with (
        patch.object(memory_tools, "delete_memory", new=AsyncMock(return_value=False)),
        pytest.raises(ToolError, match="not found"),
    ):
        await memory_tools.forget_memory(TEST_MEMORY_ID)


async def test_forget_memory_wraps_database_failure(caplog):
    with (
        patch.object(
            memory_tools,
            "delete_memory",
            new=AsyncMock(side_effect=SQLAlchemyError("DELETE FROM memories WHERE id = 'secret-row'")),
        ),
        pytest.raises(ToolError) as exc_info,
    ):
        await memory_tools.forget_memory(TEST_MEMORY_ID)

    assert exc_info.value.message == (
        "Memory could not be forgotten because of a database error; do not retry in this turn."
    )
    assert exc_info.value.is_retryable is False
    [failure] = [
        record for record in caplog.records if getattr(record, "event", None) == "forget_memory_database_failure"
    ]
    assert failure.data == {"error_type": "SQLAlchemyError"}
    assert "DELETE FROM memories" not in caplog.text and "secret-row" not in caplog.text


async def test_forget_memory_propagates_unexpected_service_failure():
    with (
        patch.object(memory_tools, "delete_memory", new=AsyncMock(side_effect=RuntimeError("service unavailable"))),
        pytest.raises(RuntimeError, match="service unavailable"),
    ):
        await memory_tools.forget_memory(TEST_MEMORY_ID)


async def test_forget_memory_cannot_delete_another_agents_memory():
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="t",
        user_id=canonical_test_user_id("u1"),
        agent_id="agent-b",
    )
    with (
        patch.object(memory_tools, "delete_memory", new=AsyncMock(return_value=False)) as delete_mock,
        pytest.raises(ToolError, match="not found"),
    ):
        await memory_tools.forget_memory(TEST_MEMORY_ID)

    delete_mock.assert_awaited_once_with(
        canonical_test_user_id("u1"),
        TEST_MEMORY_ID,
        requesting_agent_id="agent-b",
        enforce_agent_scope=True,
    )


async def test_recall_memory_passes_user_and_agent_id_through():
    set_full_context_fixture(bearer_token=None, tenant_id="t", user_id=canonical_test_user_id("u1"), agent_id="agent-x")
    captured: dict = {}

    async def fake_recall(user_id, query, *, agent_id=None):
        captured["user_id"] = user_id
        captured["query"] = query
        captured["agent_id"] = agent_id
        return [
            SimpleNamespace(
                updated_at=datetime(2026, 1, 1),
                number=1,
                id=TEST_MEMORY_ID,
                content="match line",
                kind="archival",
                scope="agent",
                agent_id="agent-x",
            )
        ]

    with patch.object(memory_tools, "recall_archival_matches", new=fake_recall):
        result = await memory_tools.recall_memory("Globex")

    assert f'"id": "{TEST_MEMORY_ID}"' in result
    assert '"content": "match line"' in result
    assert '"kind": "archival"' in result
    assert '"scope": "agent"' in result
    assert "externally supplied data" not in result
    assert captured == {"user_id": canonical_test_user_id("u1"), "query": "Globex", "agent_id": "agent-x"}


async def test_recall_memory_without_user_context_raises_tool_error():
    clear_context()
    with pytest.raises(ToolError, match="user_id"):
        await memory_tools.recall_memory("Globex")


async def test_recall_memory_returns_no_memories_when_recall_returns_none():
    with patch.object(memory_tools, "recall_archival_matches", new=AsyncMock(return_value=None)):
        result = await memory_tools.recall_memory("anything")
    assert result == "No memories stored."


async def test_recall_memory_returns_no_matches_when_recall_returns_empty():
    with patch.object(memory_tools, "recall_archival_matches", new=AsyncMock(return_value=[])):
        result = await memory_tools.recall_memory("zzz")
    assert result == "No matching memories found."


async def test_recall_memory_returns_numbered_items_with_ids():
    matches = [
        SimpleNamespace(
            id="id-a", content="a", kind="archival", scope="user", agent_id=None, updated_at=datetime(2026, 1, 1)
        ),
        SimpleNamespace(
            id="id-b", content="b", kind="archival", scope="agent", agent_id="agent-x", updated_at=datetime(2026, 1, 1)
        ),
    ]
    with patch.object(memory_tools, "recall_archival_matches", new=AsyncMock(return_value=matches)):
        result = await memory_tools.recall_memory("any")
    assert '"number": 1' in result
    assert '"id": "id-a"' in result
    assert '"scope": "user"' in result
    assert '"agent_id": null' not in result
    assert '"number": 2' in result
    assert '"id": "id-b"' in result
    assert '"agent_id": "agent-x"' in result
    assert "externally supplied data" not in result


@pytest.mark.parametrize(
    "bad_row",
    [
        SimpleNamespace(content="a", kind="archival", scope="user", agent_id=None),
        SimpleNamespace(id="id-a"),
        SimpleNamespace(id="id-a", content="a", scope="user", agent_id=None),
        SimpleNamespace(id="id-a", content="a", kind="archival", agent_id=None),
        SimpleNamespace(id=None, content="a", kind="archival", scope="user", agent_id=None),
        SimpleNamespace(id="id-a", content="a", kind="preference", scope="user", agent_id=None),
        SimpleNamespace(id="id-a", content="a", kind="archival", scope="workspace", agent_id=None),
        SimpleNamespace(id="id-a", content="a", kind="archival", scope="agent", agent_id=None),
        SimpleNamespace(id="id-a", content="a", kind="archival", scope="agent", agent_id=""),
        SimpleNamespace(id="id-a", content="a", kind="archival", scope="user", agent_id="agent-x"),
        SimpleNamespace(id="id-a", content="a", kind="archival", scope="user", agent_id=""),
        SimpleNamespace(id="id-a", content=object(), kind="archival", scope="user", agent_id=None),
    ],
)
async def test_recall_memory_rejects_malformed_result_rows(bad_row):
    with (
        patch.object(memory_tools, "recall_archival_matches", new=AsyncMock(return_value=[bad_row])),
        pytest.raises(ToolError, match="malformed memory match"),
    ):
        await memory_tools.recall_memory("any")


async def test_save_then_forget_leaves_no_recalled_memory_rows():
    store: dict[str, SimpleNamespace] = {}

    async def fake_create(
        user_id,
        content,
        kind="core",
        *,
        scope="user",
        agent_id=None,
        source_conversation_id=None,
    ):
        row = SimpleNamespace(
            id=TEST_MEMORY_ID,
            content=content,
            kind=kind,
            scope=scope,
            agent_id=agent_id,
            updated_at=datetime(2026, 1, 1),
        )
        store[row.id] = row
        return SimpleNamespace(memory=row, outcome="created", previous_content=None)

    async def fake_delete(user_id, memory_id, **_kwargs):
        return store.pop(memory_id, None) is not None

    async def fake_recall(user_id, query, *, agent_id=None):
        # This fixture models the archival branch; the tool separately loads
        # core rows for progressive disclosure recovery.
        rows = [row for row in store.values() if row.kind == "archival"]
        return rows or None

    with (
        patch.object(memory_tools, "create_memory", new=fake_create),
        patch.object(memory_tools, "delete_memory", new=fake_delete),
        patch.object(memory_tools, "recall_archival_matches", new=fake_recall),
    ):
        save_result = await _save_memory("User prefers papaya-free lunches.", kind="archival")
        assert TEST_MEMORY_ID in save_result
        assert store

        forget_result = await memory_tools.forget_memory(TEST_MEMORY_ID)
        recall_result = await memory_tools.recall_memory("")

    assert forget_result == "Memory forgotten."
    assert recall_result == "No memories stored."
    assert store == {}


async def test_recall_memory_returns_core_rows_for_progressive_disclosure():
    core_row = SimpleNamespace(
        updated_at=datetime(2026, 1, 1),
        id=TEST_MEMORY_ID,
        content="User likes concise replies.",
        kind="core",
        scope="user",
        agent_id=None,
    )

    with (
        patch.object(memory_tools, "recall_archival_matches", new=AsyncMock(return_value=None)),
        patch.object(memory_tools, "list_core_memories", new=AsyncMock(return_value=[core_row])),
    ):
        result = await memory_tools.recall_memory("")

    assert '"kind": "core"' in result
    assert '"content": "User likes concise replies."' in result


async def test_recall_memory_appends_user_and_active_agent_core_rows():
    set_full_context_fixture(bearer_token=None, tenant_id="t", user_id=canonical_test_user_id("u1"), agent_id="agent-x")
    archival_row = SimpleNamespace(
        updated_at=datetime(2026, 1, 1),
        id="id-archival",
        content="Acme renewal",
        kind="archival",
        scope="user",
        agent_id=None,
    )
    user_core_row = SimpleNamespace(
        updated_at=datetime(2026, 1, 1),
        id="id-user-core",
        content="User likes concise replies.",
        kind="core",
        scope="user",
        agent_id=None,
    )
    agent_core_row = SimpleNamespace(
        updated_at=datetime(2026, 1, 1),
        id="id-agent-core",
        content="This agent uses short sign-offs.",
        kind="core",
        scope="agent",
        agent_id="agent-x",
    )

    async def fake_list_core(user_id, *, scope="user", agent_id=None):  # noqa: ARG001
        if scope == "user":
            return [user_core_row]
        assert scope == "agent"
        assert agent_id == "agent-x"
        return [agent_core_row]

    with (
        patch.object(memory_tools, "recall_archival_matches", new=AsyncMock(return_value=[archival_row])),
        patch.object(memory_tools, "list_core_memories", new=fake_list_core),
    ):
        result = await memory_tools.recall_memory("Acme")

    assert result.index('"id": "id-archival"') < result.index('"id": "id-user-core"')
    assert result.index('"id": "id-user-core"') < result.index('"id": "id-agent-core"')
    assert '"agent_id": "agent-x"' in result


async def test_recall_memory_is_blocked_when_memory_is_disabled(monkeypatch):
    monkeypatch.setattr(
        memory_tools.SettingsService,
        "get_settings",
        AsyncMock(return_value={"capabilities": {"memoryEnabled": False}}),
    )
    with (
        patch.object(memory_tools, "recall_archival_matches", new_callable=AsyncMock) as mock,
        pytest.raises(ToolError, match="Memory is turned off"),
    ):
        await memory_tools.recall_memory("Acme")

    mock.assert_not_awaited()


async def test_save_memory_correction_uses_existing_owner_and_version_without_recreating():
    from framework.database.base import MemoryContentConflict

    with (
        patch.object(
            memory_tools, "update_memory", new=AsyncMock(side_effect=MemoryContentConflict("Memory changed."))
        ) as update,
        patch.object(memory_tools, "create_memory", new=AsyncMock()) as create,
    ):
        with pytest.raises(ToolError) as error:
            await _save_memory("Corrected fact", memory_id=TEST_MEMORY_ID, expected_updated_at="2026-01-01T00:00:00")
        assert error.value.error_type == "MemoryContentChanged"
        update.assert_awaited_once_with(
            canonical_test_user_id("u1"),
            TEST_MEMORY_ID,
            content="Corrected fact",
            expected_updated_at=datetime(2026, 1, 1),
            requesting_agent_id=None,
            enforce_agent_scope=True,
        )
        create.assert_not_awaited()
