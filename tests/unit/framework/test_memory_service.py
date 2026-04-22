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


async def test_update_rejects_core_with_too_many_entries():
    too_many_entries = "\n".join(f"- item {i}" for i in range(21))
    with pytest.raises(ValueError, match="exceeds maximum entries"):
        await memory_service.update_memory_block("u1", too_many_entries, "core")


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


async def test_update_with_cas_reads_expected_updated_at_and_succeeds():
    existing = _make_block(content="old")
    expected_at = existing.updated_at
    mock_db = AsyncMock()
    mock_db.get_memory_block = AsyncMock(return_value=existing)
    mock_db.upsert_memory_block = AsyncMock(return_value=_make_block(content="new"))

    with (
        patch.object(memory_service, "get_database", return_value=mock_db),
        patch.object(memory_service, "invalidate_user_prompt_block_cache") as mock_inv,
    ):
        result = await memory_service.update_memory_block_with_cas("u1", "new", "core")

    mock_db.upsert_memory_block.assert_awaited_once_with(
        "u1",
        "user",
        "u1",
        "core",
        "new",
        expected_updated_at=expected_at,
        check_cas=True,
    )
    assert result.content == "new"
    mock_inv.assert_called_once()


async def test_update_with_cas_raises_on_conflict_and_does_not_retry():
    """First conflict raises MemoryBlockConflict — no silent overwrite via retry
    of the caller's now-stale content."""
    existing = _make_block(content="old")
    mock_db = AsyncMock()
    mock_db.get_memory_block = AsyncMock(return_value=existing)
    mock_db.upsert_memory_block = AsyncMock(return_value=None)  # CAS failed

    with (
        patch.object(memory_service, "get_database", return_value=mock_db),
        patch.object(memory_service, "invalidate_user_prompt_block_cache") as mock_inv,
        pytest.raises(memory_service.MemoryBlockConflict, match="modified concurrently"),
    ):
        await memory_service.update_memory_block_with_cas("u1", "new", "core")

    assert mock_db.upsert_memory_block.await_count == 1
    mock_inv.assert_not_called()


async def test_update_with_cas_skips_invalidation_for_archival():
    existing = _make_block(content="old", block_type="archival")
    mock_db = AsyncMock()
    mock_db.get_memory_block = AsyncMock(return_value=existing)
    mock_db.upsert_memory_block = AsyncMock(return_value=_make_block(content="new", block_type="archival"))

    with (
        patch.object(memory_service, "get_database", return_value=mock_db),
        patch.object(memory_service, "invalidate_user_prompt_block_cache") as mock_inv,
    ):
        await memory_service.update_memory_block_with_cas("u1", "new", "archival")

    mock_inv.assert_not_called()


async def test_cas_update_returns_none_on_conflict_and_skips_invalidation():
    mock_db = AsyncMock()
    mock_db.cas_update_memory_blocks_atomic = AsyncMock(return_value=None)
    updates = [("core", "updated core", None)]

    with (
        patch.object(memory_service, "get_database", return_value=mock_db),
        patch.object(memory_service, "invalidate_user_prompt_block_cache") as mock_inv,
    ):
        result = await memory_service.cas_update_memory_blocks_atomic("u1", updates)

    assert result is None
    mock_inv.assert_not_called()


async def test_cas_update_invalidates_cache_when_core_updated():
    mock_db = AsyncMock()
    mock_result = [_make_block(content="updated core")]
    mock_db.cas_update_memory_blocks_atomic = AsyncMock(return_value=mock_result)
    updates = [("core", "updated core", None)]

    with (
        patch.object(memory_service, "get_database", return_value=mock_db),
        patch.object(memory_service, "invalidate_user_prompt_block_cache") as mock_inv,
    ):
        result = await memory_service.cas_update_memory_blocks_atomic("u1", updates)

    assert result == mock_result
    mock_inv.assert_called_once()


async def test_cas_update_skips_cache_invalidation_for_archival_only():
    mock_db = AsyncMock()
    mock_result = [_make_block(content="updated archival", block_type="archival")]
    mock_db.cas_update_memory_blocks_atomic = AsyncMock(return_value=mock_result)
    updates = [("archival", "updated archival", None)]

    with (
        patch.object(memory_service, "get_database", return_value=mock_db),
        patch.object(memory_service, "invalidate_user_prompt_block_cache") as mock_inv,
    ):
        result = await memory_service.cas_update_memory_blocks_atomic("u1", updates)

    assert result == mock_result
    mock_inv.assert_not_called()


async def test_recall_archival_returns_none_when_block_missing():
    with patch.object(memory_service, "get_memory_block", new=AsyncMock(return_value=None)):
        result = await memory_service.recall_archival("u1", "query")

    assert result is None


async def test_recall_archival_returns_none_when_block_is_empty():
    with patch.object(
        memory_service,
        "get_memory_block",
        new=AsyncMock(return_value=_make_block(content="", block_type="archival")),
    ):
        result = await memory_service.recall_archival("u1", "query")

    assert result is None


async def test_recall_archival_delegates_to_search():
    block = _make_block(content="line one\nline two", block_type="archival")
    with (
        patch.object(memory_service, "get_memory_block", new=AsyncMock(return_value=block)),
        patch.object(memory_service, "search_archival_memory", return_value=["line one"]) as mock_search,
    ):
        result = await memory_service.recall_archival("u1", "line")

    assert result == ["line one"]
    mock_search.assert_called_once_with("line one\nline two", "line")
