from unittest.mock import AsyncMock, patch

import pytest

from framework.database.base import MemoryBlockData
from framework.memory import memory_service
from framework.memory.memory_service import MemoryUpdate

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


def _make_block(
    content: str = "test",
    block_type: str = "core",
    subject_type: str = "user",
    subject_id: str = "u1",
) -> MemoryBlockData:
    return MemoryBlockData(
        id="b1",
        subject_type=subject_type,
        subject_id=subject_id,
        block_type=block_type,
        content=content,
        owner_user_id="u1",
        created_at="2026-01-01T00:00:00",
        updated_at="2026-01-01T00:00:00",
    )


# --- _scope_to_subject ----------------------------------------------------


def test_scope_to_subject_user():
    assert memory_service._scope_to_subject("u1", "user", None) == ("user", "u1")


def test_scope_to_subject_user_with_agent_id_raises():
    """A stray ``agent_id`` on user-scope is a footgun (caller probably meant
    scope='agent') — fail loud instead of silently dropping it."""
    with pytest.raises(ValueError, match="agent_id is only valid with scope='agent'"):
        memory_service._scope_to_subject("u1", "user", "agent-x")


def test_scope_to_subject_agent():
    assert memory_service._scope_to_subject("u1", "agent", "agent-x") == ("agent", "u1:agent-x")


def test_scope_to_subject_agent_requires_agent_id():
    with pytest.raises(ValueError, match="agent_id"):
        memory_service._scope_to_subject("u1", "agent", None)


def test_scope_to_subject_agent_rejects_empty_agent_id():
    with pytest.raises(ValueError, match="agent_id"):
        memory_service._scope_to_subject("u1", "agent", "")


def test_scope_to_subject_unknown_scope():
    with pytest.raises(ValueError, match="unknown scope"):
        memory_service._scope_to_subject("u1", "session", None)


# --- update_memory_block (LWW) -------------------------------------------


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


async def test_update_rejects_unknown_block_type():
    with pytest.raises(ValueError, match="unknown block_type"):
        await memory_service.update_memory_block("u1", "x", "scratch")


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


async def test_update_agent_scope_writes_to_agent_subject():
    mock_db = AsyncMock()
    mock_db.upsert_memory_block = AsyncMock(return_value=_make_block(subject_type="agent", subject_id="u1:agent-x"))

    with (
        patch.object(memory_service, "get_database", return_value=mock_db),
        patch.object(memory_service, "invalidate_user_prompt_block_cache"),
    ):
        await memory_service.update_memory_block("u1", "new", "core", scope="agent", agent_id="agent-x")

    mock_db.upsert_memory_block.assert_awaited_once_with("u1", "agent", "u1:agent-x", "core", "new")


async def test_delete_skips_cache_invalidation_when_nothing_deleted():
    mock_db = AsyncMock()
    mock_db.delete_memory_block = AsyncMock(return_value=False)

    with (
        patch.object(memory_service, "get_database", return_value=mock_db),
        patch.object(memory_service, "invalidate_user_prompt_block_cache") as mock_inv,
    ):
        await memory_service.delete_memory_block("u1", "core")

    mock_inv.assert_not_called()


async def test_delete_agent_scope_targets_agent_subject():
    mock_db = AsyncMock()
    mock_db.delete_memory_block = AsyncMock(return_value=True)

    with (
        patch.object(memory_service, "get_database", return_value=mock_db),
        patch.object(memory_service, "invalidate_user_prompt_block_cache"),
    ):
        await memory_service.delete_memory_block("u1", "core", scope="agent", agent_id="agent-x")

    mock_db.delete_memory_block.assert_awaited_once_with("u1", "agent", "u1:agent-x", "core")


# --- update_memory_block_with_cas (CAS, no retry) -------------------------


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


async def test_update_with_cas_agent_scope_uses_agent_subject():
    existing = _make_block(content="old", subject_type="agent", subject_id="u1:agent-x")
    expected_at = existing.updated_at
    mock_db = AsyncMock()
    mock_db.get_memory_block = AsyncMock(return_value=existing)
    mock_db.upsert_memory_block = AsyncMock(
        return_value=_make_block(content="new", subject_type="agent", subject_id="u1:agent-x")
    )

    with (
        patch.object(memory_service, "get_database", return_value=mock_db),
        patch.object(memory_service, "invalidate_user_prompt_block_cache"),
    ):
        await memory_service.update_memory_block_with_cas("u1", "new", "core", scope="agent", agent_id="agent-x")

    mock_db.get_memory_block.assert_awaited_once_with("u1", "agent", "u1:agent-x", "core")
    mock_db.upsert_memory_block.assert_awaited_once_with(
        "u1",
        "agent",
        "u1:agent-x",
        "core",
        "new",
        expected_updated_at=expected_at,
        check_cas=True,
    )


async def test_update_with_cas_agent_scope_requires_agent_id():
    with pytest.raises(ValueError, match="agent_id"):
        await memory_service.update_memory_block_with_cas("u1", "new", "core", scope="agent")


# --- cas_update_memory_blocks_atomic (multi-block, multi-scope) -----------


async def test_cas_update_returns_none_on_conflict_and_skips_invalidation():
    mock_db = AsyncMock()
    mock_db.cas_update_memory_blocks_atomic = AsyncMock(return_value=None)
    updates = [MemoryUpdate(block_type="core", content="updated core")]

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
    updates = [MemoryUpdate(block_type="core", content="updated core")]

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
    updates = [MemoryUpdate(block_type="archival", content="updated archival")]

    with (
        patch.object(memory_service, "get_database", return_value=mock_db),
        patch.object(memory_service, "invalidate_user_prompt_block_cache") as mock_inv,
    ):
        result = await memory_service.cas_update_memory_blocks_atomic("u1", updates)

    assert result == mock_result
    mock_inv.assert_not_called()


async def test_cas_update_translates_scope_to_subject_per_update():
    """User-scope and agent-scope updates in one batch translate to the
    correct (subject_type, subject_id) pair for each row."""
    mock_db = AsyncMock()
    mock_db.cas_update_memory_blocks_atomic = AsyncMock(return_value=[_make_block()])

    updates = [
        MemoryUpdate(block_type="core", content="user core", scope="user"),
        MemoryUpdate(block_type="core", content="agent core", scope="agent", agent_id="agent-x"),
        MemoryUpdate(block_type="archival", content="agent archival", scope="agent", agent_id="agent-x"),
    ]

    with (
        patch.object(memory_service, "get_database", return_value=mock_db),
        patch.object(memory_service, "invalidate_user_prompt_block_cache"),
    ):
        await memory_service.cas_update_memory_blocks_atomic("u1", updates)

    mock_db.cas_update_memory_blocks_atomic.assert_awaited_once_with(
        "u1",
        [
            ("user", "u1", "core", "user core", None),
            ("agent", "u1:agent-x", "core", "agent core", None),
            ("agent", "u1:agent-x", "archival", "agent archival", None),
        ],
    )


async def test_cas_update_validates_each_update_content():
    """Validation runs over every update before any DB call so an oversized
    archival aborts even when paired with a valid core update."""
    mock_db = AsyncMock()

    updates = [
        MemoryUpdate(block_type="core", content="ok"),
        MemoryUpdate(block_type="archival", content="x" * 8001),
    ]

    with (
        patch.object(memory_service, "get_database", return_value=mock_db),
        pytest.raises(ValueError, match="exceeds maximum size"),
    ):
        await memory_service.cas_update_memory_blocks_atomic("u1", updates)

    mock_db.cas_update_memory_blocks_atomic.assert_not_called()


def test_memory_update_agent_scope_requires_agent_id():
    """``MemoryUpdate`` validates at construction so the error fires before any
    DB call — callers can't accidentally build a half-formed agent-scope write
    that would silently fall through to user-scope or surface late."""
    with pytest.raises(ValueError, match="scope='agent' requires agent_id"):
        MemoryUpdate(block_type="core", content="ok", scope="agent")


def test_memory_update_user_scope_rejects_agent_id():
    """A stray ``agent_id`` on user-scope is the silent footgun this validates
    against — a caller who meant ``scope='agent'`` but forgot the scope kwarg
    would otherwise drop the ``agent_id`` and write to user-scope."""
    with pytest.raises(ValueError, match="agent_id is only valid with scope='agent'"):
        MemoryUpdate(block_type="core", content="ok", agent_id="agent-x")


# --- recall_archival ------------------------------------------------------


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


async def test_recall_archival_agent_scope_passes_through():
    block = _make_block(content="agent line", block_type="archival")
    captured: dict = {}

    async def fake_get(user_id, block_type, *, scope="user", agent_id=None):
        captured["scope"] = scope
        captured["agent_id"] = agent_id
        return block

    with (
        patch.object(memory_service, "get_memory_block", new=fake_get),
        patch.object(memory_service, "search_archival_memory", return_value=["agent line"]),
    ):
        result = await memory_service.recall_archival("u1", "line", scope="agent", agent_id="agent-x")

    assert result == ["agent line"]
    assert captured == {"scope": "agent", "agent_id": "agent-x"}
