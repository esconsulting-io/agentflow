from unittest.mock import AsyncMock, patch

import pytest

from framework.database.base import MemoryBlockData
from framework.memory import memory_service

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


def _make_block(content: str = "test", block_type: str = "core") -> MemoryBlockData:
    return MemoryBlockData(
        id="b1",
        subject_type="user",
        subject_id="u1",
        block_type=block_type,
        content=content,
        owner_user_id="u1",
        created_at="2026-01-01T00:00:00",
        updated_at="2026-01-01T00:00:00",
    )


async def test_update_rejects_oversized_core():
    with pytest.raises(ValueError, match="exceeds maximum size"):
        await memory_service.update_memory_block("u1", "x" * 4001, "core")


async def test_update_rejects_oversized_archival():
    with pytest.raises(ValueError, match="exceeds maximum size"):
        await memory_service.update_memory_block("u1", "x" * 8001, "archival")


async def test_update_core_invalidates_cache():
    mock_db = AsyncMock()
    mock_db.upsert_memory_block = AsyncMock(return_value=_make_block())

    with (
        patch.object(memory_service, "get_database", return_value=mock_db),
        patch.object(memory_service, "invalidate_user_prompt_block_cache") as mock_inv,
    ):
        await memory_service.update_memory_block("u1", "new", "core")

    mock_inv.assert_called_once()


async def test_update_archival_skips_cache_invalidation():
    mock_db = AsyncMock()
    mock_db.upsert_memory_block = AsyncMock(return_value=_make_block(block_type="archival"))

    with (
        patch.object(memory_service, "get_database", return_value=mock_db),
        patch.object(memory_service, "invalidate_user_prompt_block_cache") as mock_inv,
    ):
        await memory_service.update_memory_block("u1", "new", "archival")

    mock_inv.assert_not_called()


async def test_delete_skips_cache_invalidation_when_nothing_deleted():
    mock_db = AsyncMock()
    mock_db.delete_memory_block = AsyncMock(return_value=False)

    with (
        patch.object(memory_service, "get_database", return_value=mock_db),
        patch.object(memory_service, "invalidate_user_prompt_block_cache") as mock_inv,
    ):
        await memory_service.delete_memory_block("u1", "core")

    mock_inv.assert_not_called()
