from unittest.mock import AsyncMock, patch

import pytest

from framework.context.tool_context import clear_context, set_full_context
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

    mock.assert_awaited_once_with("u1", "User likes Python.", "core")
    assert result == "Memory updated."


async def test_update_memory_archival():
    with patch.object(memory_tools, "update_memory_block_with_cas", new_callable=AsyncMock) as mock:
        result = await memory_tools.update_memory("Globex renewal $400k", block_type="archival")

    mock.assert_awaited_once_with("u1", "Globex renewal $400k", "archival")
    assert result == "Memory updated."


async def test_update_memory_returns_error_on_oversized_content():
    with patch.object(memory_tools, "update_memory_block_with_cas", side_effect=ValueError("too big")):
        result = await memory_tools.update_memory("x" * 10000)

    assert "rejected" in result.lower()
    assert "too big" in result.lower()


async def test_update_memory_rejects_invalid_block_type():
    result = await memory_tools.update_memory("test", block_type="invalid")
    assert "invalid" in result.lower()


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
