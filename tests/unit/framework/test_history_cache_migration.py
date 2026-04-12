"""Tests for the SharedCache migration in ``history_rebuilder``.

Covers:
- A rebuilt history is written through the shared cache
- A subsequent call with no new parts hits the cache and avoids a full rebuild
- A subsequent call with new parts falls through to a full rebuild
- Cache keys are tenant-scoped so two tenants with the same conversation
  id never collide
- Roles stored as ``MessageRole`` round-trip through Redis-style JSON
  serialization as plain strings (the downstream contract already
  accepts both)
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from framework.agents import history_rebuilder
from framework.models.enums import MessageRole
from framework.utils.shared_cache import SharedCache

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.fixture(autouse=True)
def _isolate_history_cache(monkeypatch):
    """Per-test fresh SharedCache so state doesn't leak between tests.

    Also forces ``REDIS_URL`` to ``None`` so the SharedCache falls back
    to the in-process LRU. Without this, CI (which runs a real Redis)
    would persist cache entries across tests via the shared Redis
    namespace, poisoning later tests with earlier tests' data.
    """
    from config import settings as config_settings

    monkeypatch.setattr(config_settings, "REDIS_URL", None, raising=False)

    fresh = SharedCache(cache_name="history_migration_test", ttl_sec=60)
    monkeypatch.setattr(history_rebuilder, "_history_cache", fresh)
    yield fresh


def _part(seq: int, part_type: str = "user", content: str = "msg", call_id: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        part_id=f"p{seq}",
        seq=seq,
        part_type=part_type,
        content=content,
        call_id=call_id,
        parent_call_id=None,
        tool_name=None,
        input_data=None,
        output_data=None,
        error_info=None,
        extra_metadata=None,
        enrichment_data={},
        status=None,
    )


@pytest.mark.asyncio
async def test_rebuild_writes_through_cache_on_first_call(monkeypatch):
    monkeypatch.setattr(
        history_rebuilder,
        "get_current_tenant",
        lambda: "tenant-a",
    )

    parts = [_part(1, "user", "hello"), _part(2, "agent", "hi", call_id="a1")]

    with patch(
        "framework.services.conversation_service.ConversationService.get_conversation_parts",
        new_callable=AsyncMock,
        return_value=parts,
    ):
        history = await history_rebuilder.rebuild("conv-1")

    assert len(history) == 2
    # Cache should now contain a snapshot for this tenant+conversation.
    cached = await history_rebuilder._history_cache.get("tenant-a:conv-1")
    assert isinstance(cached, dict)
    assert cached["max_seq"] == 2
    assert len(cached["history"]) == 2


@pytest.mark.asyncio
async def test_rebuild_hit_returns_cached_without_full_rebuild(monkeypatch):
    monkeypatch.setattr(
        history_rebuilder,
        "get_current_tenant",
        lambda: "tenant-a",
    )

    parts = [_part(1, "user", "hello"), _part(2, "agent", "hi", call_id="a1")]

    get_parts = AsyncMock(return_value=parts)
    with patch(
        "framework.services.conversation_service.ConversationService.get_conversation_parts",
        new=get_parts,
    ):
        await history_rebuilder.rebuild("conv-1")

        # Second call: mock returns NO new parts when queried with min_seq=2.
        async def _no_new(conversation_id, *, limit=None, min_seq=None):  # noqa: ARG001
            return []

        get_parts.side_effect = _no_new
        history = await history_rebuilder.rebuild("conv-1")

    assert len(history) == 2


@pytest.mark.asyncio
async def test_rebuild_falls_through_when_new_parts_exist(monkeypatch):
    monkeypatch.setattr(
        history_rebuilder,
        "get_current_tenant",
        lambda: "tenant-a",
    )

    initial = [_part(1, "user", "hello"), _part(2, "agent", "hi", call_id="a1")]
    with_new = initial + [_part(3, "user", "follow-up")]

    get_parts = AsyncMock(return_value=initial)
    with patch(
        "framework.services.conversation_service.ConversationService.get_conversation_parts",
        new=get_parts,
    ):
        first = await history_rebuilder.rebuild("conv-1")
        assert len(first) == 2

        # When called the second time, return a non-empty incremental delta
        # AND the full parts list on the subsequent full-rebuild call.
        call_count = {"n": 0}

        async def _with_delta(conversation_id, *, limit=None, min_seq=None):  # noqa: ARG001
            call_count["n"] += 1
            # First call = incremental query with min_seq=2; return new parts
            if call_count["n"] == 1:
                return [_part(3, "user", "follow-up")]
            # Second call = full rebuild with min_seq=None; return all parts
            return with_new

        get_parts.side_effect = _with_delta
        second = await history_rebuilder.rebuild("conv-1")

    assert len(second) == 3


@pytest.mark.asyncio
async def test_cache_keys_are_tenant_scoped(monkeypatch):
    tenant = {"current": "tenant-a"}
    monkeypatch.setattr(
        history_rebuilder,
        "get_current_tenant",
        lambda: tenant["current"],
    )

    parts_a = [_part(1, "user", "tenant-a message")]
    parts_b = [_part(1, "user", "tenant-b message")]

    get_parts_call_count = {"n": 0}

    async def _get_parts(conversation_id, *, limit=None, min_seq=None):  # noqa: ARG001
        get_parts_call_count["n"] += 1
        if tenant["current"] == "tenant-a":
            return parts_a
        return parts_b

    with patch(
        "framework.services.conversation_service.ConversationService.get_conversation_parts",
        new=_get_parts,
    ):
        # Tenant A rebuilds for conv-1 → caches
        hist_a = await history_rebuilder.rebuild("conv-1")
        assert hist_a[0]["content"] == "tenant-a message"

        # Switch to Tenant B, same conversation_id → must NOT hit tenant A's cache
        tenant["current"] = "tenant-b"
        hist_b = await history_rebuilder.rebuild("conv-1")
        assert hist_b[0]["content"] == "tenant-b message"


@pytest.mark.asyncio
async def test_message_role_enum_roundtrips_through_json_as_string():
    """``MessageRole`` subclasses ``str``, so json.dumps emits the value
    directly. This guards against a future refactor that might break the
    string-enum inheritance and silently regress our cache's round-trip.
    """
    snapshot = {
        "history": [
            {"role": MessageRole.USER, "content": "hello"},
            {"role": MessageRole.ASSISTANT, "content": "hi"},
        ],
        "seq_map": [1, 2],
        "max_seq": 2,
    }

    serialized = json.dumps(snapshot, default=str)
    roundtripped = json.loads(serialized)

    assert roundtripped["history"][0]["role"] == "user"
    assert roundtripped["history"][1]["role"] == "assistant"
    assert roundtripped["max_seq"] == 2
