from unittest.mock import AsyncMock, patch

import pytest

from framework.context.tool_context import clear_context, set_full_context
from framework.exceptions import ToolError
from framework.memory.memory_service import MemoryBlockConflict
from tools.memory import memory_tools

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def _set_user_context():
    set_full_context(bearer_token=None, tenant_id="t", user_id="u1")
    yield
    clear_context()


async def test_update_memory_delegates_to_service():
    with patch.object(memory_tools, "update_memory_block_with_cas", new_callable=AsyncMock) as mock:
        result = await memory_tools.update_memory("User likes Python.")

    mock.assert_awaited_once_with("u1", "User likes Python.", "core", scope="user", agent_id=None)
    assert result == "Memory updated."


async def test_memory_tool_schemas_expose_bounds():
    update_schema = memory_tools.update_memory.get().input_schema_openai
    assert update_schema["properties"]["content"]["maxLength"] == memory_tools.MAX_MEMORY_CONTENT_CHARS

    recall_schema = memory_tools.recall_memory.get().input_schema_openai
    assert recall_schema["properties"]["query"]["maxLength"] == memory_tools.MAX_MEMORY_QUERY_CHARS


async def test_update_memory_without_user_context_returns_error():
    clear_context()
    with patch.object(memory_tools, "update_memory_block_with_cas", new_callable=AsyncMock) as mock:
        result = await memory_tools.update_memory("User likes Python.")

    mock.assert_not_awaited()
    assert result == "Cannot save memory: no active user in context."


async def test_update_memory_rejects_core_content_above_core_limit_before_service():
    content = "x" * (memory_tools.BLOCK_SIZE_LIMITS["core"] + 1)
    with patch.object(memory_tools, "update_memory_block_with_cas", new_callable=AsyncMock) as mock:
        result = await memory_tools.update_memory(content, block_type="core")

    mock.assert_not_awaited()
    assert "core memory cannot exceed" in result


async def test_update_memory_archival():
    with patch.object(memory_tools, "update_memory_block_with_cas", new_callable=AsyncMock) as mock:
        result = await memory_tools.update_memory("Globex renewal $400k", block_type="archival")

    mock.assert_awaited_once_with("u1", "Globex renewal $400k", "archival", scope="user", agent_id=None)
    assert result == "Memory updated."


async def test_update_memory_returns_error_on_oversized_content():
    with patch.object(memory_tools, "update_memory_block_with_cas", side_effect=ValueError("too big")):
        result = await memory_tools.update_memory("x" * 10000)

    assert "rejected" in result.lower()
    assert "core memory cannot exceed" in result.lower()


async def test_update_memory_rejects_invalid_block_type():
    result = await memory_tools.update_memory("test", block_type="invalid")
    assert "invalid" in result.lower()


async def test_update_memory_rejects_invalid_scope():
    result = await memory_tools.update_memory("test", scope="session")
    assert "invalid scope" in result.lower()


async def test_update_memory_reports_concurrent_conflict():
    """On `MemoryBlockConflict`, the tool must surface the "not applied"
    message to the LLM instead of silently overwriting — this is the
    entire point of the CAS guard."""
    with patch.object(
        memory_tools,
        "update_memory_block_with_cas",
        side_effect=MemoryBlockConflict("memory block 'core' was modified concurrently"),
    ):
        result = await memory_tools.update_memory("User prefers concise replies.")

    assert result == "Memory update conflicted with a concurrent write and was not applied."


async def test_update_memory_agent_scope_passes_agent_id():
    """``scope='agent'`` must pull ``agent_id`` from context and forward it
    to the service so the write hits the per-(user, agent) row."""
    set_full_context(bearer_token=None, tenant_id="t", user_id="u1", agent_id="agent-x")
    with patch.object(memory_tools, "update_memory_block_with_cas", new_callable=AsyncMock) as mock:
        result = await memory_tools.update_memory("Use shorter replies for this agent.", scope="agent")

    mock.assert_awaited_once_with(
        "u1", "Use shorter replies for this agent.", "core", scope="agent", agent_id="agent-x"
    )
    assert result == "Memory updated."


async def test_update_memory_agent_scope_without_agent_id_returns_error():
    """The LLM must recover gracefully — return a string, do not raise."""
    with patch.object(memory_tools, "update_memory_block_with_cas", new_callable=AsyncMock) as mock:
        result = await memory_tools.update_memory("data", scope="agent")

    mock.assert_not_awaited()
    assert result == "Cannot save agent-scope memory: no active agent in context."


async def test_recall_memory_passes_user_and_agent_id_through():
    """The tool is a thin wrapper around ``recall_archival`` — confirm it
    forwards ``user_id`` from context and the active ``agent_id``. Scope
    concatenation logic itself is covered in test_memory_service.py."""
    set_full_context(bearer_token=None, tenant_id="t", user_id="u1", agent_id="agent-x")
    captured: dict = {}

    async def fake_recall(user_id, query, *, agent_id=None):
        captured["user_id"] = user_id
        captured["query"] = query
        captured["agent_id"] = agent_id
        return ["match line"]

    with patch.object(memory_tools, "recall_archival", new=fake_recall):
        result = await memory_tools.recall_memory("Globex")

    assert result == "match line"
    assert captured == {"user_id": "u1", "query": "Globex", "agent_id": "agent-x"}


async def test_recall_memory_without_user_context_raises_tool_error():
    clear_context()
    with pytest.raises(ToolError, match="user_id"):
        await memory_tools.recall_memory("Globex")


async def test_recall_memory_no_agent_id_when_no_agent_in_context():
    """Without an active agent, ``agent_id`` falls through as None — recall
    stays user-scope only."""
    set_full_context(bearer_token=None, tenant_id="t", user_id="u1")
    captured: dict = {}

    async def fake_recall(user_id, query, *, agent_id=None):
        captured["agent_id"] = agent_id
        return []

    with patch.object(memory_tools, "recall_archival", new=fake_recall):
        await memory_tools.recall_memory("any")

    assert captured["agent_id"] is None


async def test_recall_memory_returns_no_memories_when_recall_returns_none():
    set_full_context(bearer_token=None, tenant_id="t", user_id="u1")
    with patch.object(memory_tools, "recall_archival", new=AsyncMock(return_value=None)):
        result = await memory_tools.recall_memory("anything")
    assert result == "No memories stored."


async def test_recall_memory_returns_no_matches_when_recall_returns_empty():
    set_full_context(bearer_token=None, tenant_id="t", user_id="u1")
    with patch.object(memory_tools, "recall_archival", new=AsyncMock(return_value=[])):
        result = await memory_tools.recall_memory("zzz")
    assert result == "No matching memories found."


async def test_recall_memory_joins_lines_with_newline():
    set_full_context(bearer_token=None, tenant_id="t", user_id="u1")
    with patch.object(memory_tools, "recall_archival", new=AsyncMock(return_value=["a", "b", "c"])):
        result = await memory_tools.recall_memory("any")
    assert result == "a\nb\nc"
