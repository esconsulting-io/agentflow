from unittest.mock import AsyncMock, patch

import pytest

from framework.context.blocks.memory import build_user_memory_block
from framework.context.tool_context import clear_context, set_full_context
from framework.database.base import MemoryBlockData

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def _clean_context():
    clear_context()
    yield
    clear_context()


def _make_block(content: str) -> MemoryBlockData:
    return MemoryBlockData(
        id="b1",
        subject_type="user",
        subject_id="u1",
        block_type="core",
        content=content,
        owner_user_id="u1",
        created_at="2026-01-01T00:00:00",
        updated_at="2026-01-01T00:00:00",
    )


async def test_returns_empty_when_no_user_id():
    assert await build_user_memory_block() == ""


async def test_returns_wrapped_content():
    set_full_context(bearer_token=None, tenant_id="t", user_id="u1")
    mock_db = AsyncMock()
    mock_db.get_memory_block = AsyncMock(return_value=_make_block("User prefers concise answers."))

    with patch("framework.memory.memory_service.get_database", return_value=mock_db):
        result = await build_user_memory_block()

    assert result == "<user_memory>\nUser prefers concise answers.\n</user_memory>"
