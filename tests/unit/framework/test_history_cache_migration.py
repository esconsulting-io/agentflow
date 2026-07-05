"""Tests for the SharedCache migration in ``history_rebuilder``.

Covers:
- A rebuilt history is written through the shared cache
- A subsequent call at the same replay_version hits the cache and avoids a
  full rebuild
- A subsequent call whose replay_version changed falls through to a full
  rebuild
- Cache keys are tenant-scoped so two tenants with the same conversation
  id never collide
- Roles stored as ``MessageRole`` round-trip through Redis-style JSON
  serialization as plain strings (the downstream contract already
  accepts both)
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from config import settings as config_settings
from framework.agents import history_rebuilder
from framework.agents.message_seq import SEQ_KEY, message_seq, strip_seq_keys
from framework.database.base import ConversationPartData
from framework.models.enums import MessageRole
from framework.prompts.system_context import system_event_block
from framework.tools import result_serialization
from framework.utils.async_tasks import drain_background_tasks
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
    monkeypatch.setattr(config_settings, "REDIS_URL", None, raising=False)

    fresh = SharedCache(cache_name="history_migration_test", ttl_sec=60)
    fresh_sub_agent = SharedCache(cache_name="sub_agent_history_migration_test", ttl_sec=60)
    monkeypatch.setattr(history_rebuilder, "_history_cache", fresh)
    monkeypatch.setattr(history_rebuilder, "_sub_agent_history_cache", fresh_sub_agent)
    # Default the conversation lookup to a concrete replay_version so the cache
    # is actually consulted. A None replay_version (the production DB-error /
    # missing-row case) forces the full active-rows re-query and skips caching
    # entirely — tests that need that path or a changing version patch
    # ``ConversationService.get_conversation`` themselves, overriding this.
    monkeypatch.setattr(
        "framework.services.conversation_service.ConversationService.get_conversation",
        AsyncMock(return_value=SimpleNamespace(replay_version=1)),
    )
    yield fresh


def _part(
    seq: int,
    part_type: str = "user",
    content: str = "msg",
    call_id: str | None = None,
    *,
    parent_call_id: str | None = None,
    root_call_id: str | None = None,
    tool_name: str | None = None,
    input_data: dict[str, Any] | None = None,
    output_data: dict[str, Any] | None = None,
    error_info: dict[str, Any] | None = None,
    extra_metadata: dict[str, Any] | None = None,
    status: str | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=f"p{seq}",
        seq=seq,
        part_type=part_type,
        content=content,
        call_id=call_id,
        parent_call_id=parent_call_id,
        root_call_id=root_call_id,
        tool_name=tool_name,
        input_data=input_data,
        output_data=output_data,
        error_info=error_info,
        extra_metadata=extra_metadata,
        enrichment_data={},
        status=status,
    )


def _sub_agent_part(
    seq: int,
    part_type: str,
    content: str,
    *,
    call_id: str | None = None,
    parent_call_id: str = "sub_call_1",
) -> SimpleNamespace:
    return SimpleNamespace(
        id=f"sp{seq}",
        seq=seq,
        part_type=part_type,
        content=content,
        call_id=call_id,
        parent_call_id=parent_call_id,
        tool_name=None,
        input_data=None,
        output_data=None,
        error_info=None,
        extra_metadata=None,
        enrichment_data={},
        status=None,
    )


@pytest.mark.parametrize(
    ("part_type", "expected_source"),
    [
        ("tool_request", "tool_response"),
        ("sub_agent_request", "sub_agent_response"),
    ],
)
def test_retrieval_source_maps_pending_request_to_future_response_source(part_type, expected_source):
    part = SimpleNamespace(part_type=part_type, id="part_1", call_id="call_1")

    assert history_rebuilder._retrieval_source_for_response_or_pending_request_part_or_none(part) == expected_source


def test_system_event_inner_block_name_parses_only_exact_envelopes():
    assert (
        history_rebuilder._system_event_inner_block_name(
            system_event_block(
                "history_compacted",
                "summary",
                attrs={"trigger_type": "history_compaction"},
            )
        )
        == "history_compacted"
    )
    assert (
        history_rebuilder._system_event_inner_block_name("prefix\n" + system_event_block("history_compacted", ""))
        is None
    )
    assert history_rebuilder._system_event_inner_block_name("<system_events>\n</history_compacted>") is None


@pytest.mark.asyncio
async def test_rebuild_writes_through_cache_on_first_call(monkeypatch):
    monkeypatch.setattr(
        history_rebuilder,
        "get_current_tenant",
        lambda: "tenant-a",
    )

    parts = [_part(1, "user", "hello"), _part(2, "agent_text", "hi", call_id="a1")]

    with patch(
        "framework.services.conversation_service.ConversationService.get_conversation_parts",
        new_callable=AsyncMock,
        return_value=parts,
    ):
        history = await history_rebuilder.rebuild("conv-1")

    assert len(history) == 2
    # Cache should now contain a snapshot for this tenant+conversation.
    cached = await history_rebuilder._history_cache.get("tenant-a:conv-1:tz:UTC")
    assert isinstance(cached, dict)
    assert cached["schema_version"] == history_rebuilder._HISTORY_CACHE_SCHEMA_VERSION
    assert cached["replay_version"] == 1
    assert len(cached["history"]) == 2


@pytest.mark.asyncio
async def test_rebuild_hit_returns_cached_without_full_rebuild(monkeypatch):
    monkeypatch.setattr(
        history_rebuilder,
        "get_current_tenant",
        lambda: "tenant-a",
    )

    parts = [_part(1, "user", "hello"), _part(2, "agent_text", "hi", call_id="a1")]

    # The autouse fixture pins replay_version=1 for both reads. The second call
    # finds a snapshot at the matching version and returns it without ever
    # re-querying parts — exactly one DB part-load happens across both rebuilds.
    get_parts = AsyncMock(return_value=parts)
    with patch(
        "framework.services.conversation_service.ConversationService.get_conversation_parts",
        new=get_parts,
    ):
        await history_rebuilder.rebuild("conv-1")
        history = await history_rebuilder.rebuild("conv-1")

    assert len(history) == 2
    assert get_parts.await_count == 1


@pytest.mark.asyncio
async def test_rebuild_invalidates_same_seq_cache_when_replay_version_changes(monkeypatch):
    monkeypatch.setattr(history_rebuilder, "get_current_tenant", lambda: "tenant-a")

    stale = [_part(1, "agent_text", "stale", call_id="a1")]
    fresh = [_part(1, "agent_text", "fresh", call_id="a1")]

    get_parts = AsyncMock(side_effect=[stale, fresh])
    # One replay_version read per rebuild: the first caches at v1, the second
    # reads v2 and the read-time comparison invalidates the stale snapshot —
    # there is no separate write-time drift read.
    get_conversation = AsyncMock(
        side_effect=[
            SimpleNamespace(replay_version=1),
            SimpleNamespace(replay_version=2),
        ]
    )
    with (
        patch("framework.services.conversation_service.ConversationService.get_conversation_parts", new=get_parts),
        patch("framework.services.conversation_service.ConversationService.get_conversation", new=get_conversation),
    ):
        first = await history_rebuilder.rebuild("conv-1")
        second = await history_rebuilder.rebuild("conv-1")

    assert first[0]["content"] == "stale"
    assert second[0]["content"] == "fresh"
    assert [call.kwargs.get("min_seq") for call in get_parts.await_args_list] == [None, None]


@pytest.mark.asyncio
async def test_none_replay_version_forces_full_requery_and_skips_stale_snapshot(monkeypatch):
    """A None replay_version (DB error swallowed in
    ``_get_conversation_replay_version`` or a missing column) must skip the
    cache entirely and full-rebuild from active rows.

    A regenerate bumps ``replay_version`` and soft-deletes rows at the same
    seq. With no version to key freshness against, the read must not serve the
    stale snapshot (which still contains the regenerated/replaced row) — it
    must fall through to a full active-rows re-query.
    """
    monkeypatch.setattr(history_rebuilder, "get_current_tenant", lambda: "tenant-a")

    stale = [_part(1, "agent_text", "stale", call_id="a1")]
    # Active-rows re-query after the regenerate: the replaced row is gone and
    # the regenerated turn is the only active row at the same seq.
    fresh = [_part(1, "agent_text", "regenerated", call_id="a1")]

    async def _get_parts(conversation_id, *, limit=None, min_seq=None):  # noqa: ARG001
        # Every read takes the full (min_seq=None) active-rows query.
        if min_seq is None:
            return fresh if get_conversation.await_count >= 2 else stale
        raise AssertionError(f"unexpected scoped query with min_seq={min_seq}")

    # First read: concrete version primes the cache. Second read: None (the
    # swallowed-DB-error / missing-column case).
    get_conversation = AsyncMock(
        side_effect=[
            SimpleNamespace(replay_version=1),
            None,
        ]
    )

    with (
        patch("framework.services.conversation_service.ConversationService.get_conversation_parts", new=_get_parts),
        patch("framework.services.conversation_service.ConversationService.get_conversation", new=get_conversation),
    ):
        first = await history_rebuilder.rebuild("conv-1")
        second = await history_rebuilder.rebuild("conv-1")

    assert first[0]["content"] == "stale"
    # The stale snapshot must NOT be served — a full re-query returns the
    # active (regenerated) row.
    assert second[0]["content"] == "regenerated"
    # The None-version read must not write an unversioned cache entry that would
    # poison the next reader.
    cached = await history_rebuilder._history_cache.get("tenant-a:conv-1:tz:UTC")
    assert isinstance(cached, dict)
    assert cached.get("replay_version") == 1


@pytest.mark.asyncio
async def test_sub_agent_scoped_history_hits_shared_cache(monkeypatch):
    monkeypatch.setattr(history_rebuilder, "get_current_tenant", lambda: "tenant-a")

    parts = [
        _sub_agent_part(1, "user", "delegated question"),
        _sub_agent_part(2, "agent_text", "delegated answer", call_id="sub_call_1"),
    ]
    get_history = AsyncMock(return_value=parts)
    get_conversation = AsyncMock(return_value=SimpleNamespace(replay_version=1))

    with (
        patch("framework.services.conversation_service.ConversationService.get_sub_agent_history", new=get_history),
        patch("framework.services.conversation_service.ConversationService.get_conversation", new=get_conversation),
    ):
        first = await history_rebuilder.get_sub_agent_scoped_history_cached(
            "conv-1",
            "RecordsAgent",
            before_seq=42,
        )
        second = await history_rebuilder.get_sub_agent_scoped_history_cached(
            "conv-1",
            "RecordsAgent",
            before_seq=42,
        )

    assert first == second
    assert strip_seq_keys(first) == [
        {"role": "user", "content": "delegated question"},
        {"role": "assistant", "content": "delegated answer"},
    ]
    # Scoped history carries the source-row seq under ``_seq``.
    assert [message_seq(m) for m in first] == [1, 2]
    assert get_history.await_count == 1


@pytest.mark.asyncio
async def test_sub_agent_scoped_history_cache_key_includes_before_seq_boundary(monkeypatch):
    monkeypatch.setattr(history_rebuilder, "get_current_tenant", lambda: "tenant-a")

    first_parts = [
        _sub_agent_part(1, "user", "delegated question"),
        _sub_agent_part(2, "agent_text", "answer before 42", call_id="sub_call_1"),
    ]
    second_parts = [
        _sub_agent_part(1, "user", "delegated question"),
        _sub_agent_part(2, "agent_text", "answer before 42", call_id="sub_call_1"),
        _sub_agent_part(43, "user", "later delegated question"),
        _sub_agent_part(44, "agent_text", "answer before 84", call_id="sub_call_2"),
    ]
    get_history = AsyncMock(side_effect=[first_parts, second_parts])
    get_conversation = AsyncMock(return_value=SimpleNamespace(replay_version=11))

    with (
        patch("framework.services.conversation_service.ConversationService.get_sub_agent_history", new=get_history),
        patch("framework.services.conversation_service.ConversationService.get_conversation", new=get_conversation),
    ):
        first = await history_rebuilder.get_sub_agent_scoped_history_cached(
            "conv-1",
            "RecordsAgent",
            before_seq=42,
        )
        second = await history_rebuilder.get_sub_agent_scoped_history_cached(
            "conv-1",
            "RecordsAgent",
            before_seq=84,
        )

    assert first[-1]["content"] == "answer before 42"
    assert second[-1]["content"] == "answer before 84"
    assert get_history.await_count == 2
    assert [call.kwargs["before_seq"] for call in get_history.await_args_list] == [42, 84]


@pytest.mark.asyncio
async def test_sub_agent_scoped_history_rebuild_runs_off_event_loop(monkeypatch):
    monkeypatch.setattr(history_rebuilder, "get_current_tenant", lambda: "tenant-a")

    parts = [
        _sub_agent_part(1, "user", "delegated question"),
        _sub_agent_part(2, "agent_text", "delegated answer", call_id="sub_call_1"),
    ]
    get_history = AsyncMock(return_value=parts)
    get_conversation = AsyncMock(return_value=SimpleNamespace(replay_version=1))
    real_to_thread = history_rebuilder.asyncio.to_thread
    to_thread_targets: list[str] = []

    async def _recording_to_thread(func, /, *args, **kwargs):
        to_thread_targets.append(getattr(func, "__name__", repr(func)))
        return await real_to_thread(func, *args, **kwargs)

    with (
        patch("framework.services.conversation_service.ConversationService.get_sub_agent_history", new=get_history),
        patch("framework.services.conversation_service.ConversationService.get_conversation", new=get_conversation),
        patch("framework.agents.history_rebuilder.asyncio.to_thread", _recording_to_thread),
    ):
        result = await history_rebuilder.get_sub_agent_scoped_history_cached(
            "conv-offload",
            "RecordsAgent",
            before_seq=42,
        )

    assert strip_seq_keys(result) == [
        {"role": "user", "content": "delegated question"},
        {"role": "assistant", "content": "delegated answer"},
    ]
    assert to_thread_targets == ["build_sub_agent_scoped_history"]


@pytest.mark.asyncio
async def test_sub_agent_scoped_history_invalidates_on_replay_version_change(monkeypatch):
    monkeypatch.setattr(history_rebuilder, "get_current_tenant", lambda: "tenant-a")

    stale_parts = [
        _sub_agent_part(1, "user", "delegated question"),
        _sub_agent_part(2, "agent_text", "stale answer", call_id="sub_call_1"),
    ]
    fresh_parts = [
        _sub_agent_part(1, "user", "delegated question"),
        _sub_agent_part(2, "agent_text", "fresh answer", call_id="sub_call_1"),
    ]
    get_history = AsyncMock(side_effect=[stale_parts, fresh_parts])
    # One replay_version read per call: the first caches at v1, the second
    # reads v2 and the read-time comparison invalidates the stale snapshot —
    # there is no separate write-time drift read.
    get_conversation = AsyncMock(
        side_effect=[
            SimpleNamespace(replay_version=1),
            SimpleNamespace(replay_version=2),
        ]
    )

    with (
        patch("framework.services.conversation_service.ConversationService.get_sub_agent_history", new=get_history),
        patch("framework.services.conversation_service.ConversationService.get_conversation", new=get_conversation),
    ):
        first = await history_rebuilder.get_sub_agent_scoped_history_cached(
            "conv-1",
            "RecordsAgent",
            before_seq=42,
        )
        second = await history_rebuilder.get_sub_agent_scoped_history_cached(
            "conv-1",
            "RecordsAgent",
            before_seq=42,
        )

    assert first[-1]["content"] == "stale answer"
    assert second[-1]["content"] == "fresh answer"
    assert get_history.await_count == 2


@pytest.mark.asyncio
async def test_rebuild_falls_through_when_new_parts_exist(monkeypatch):
    """New parts always bump ``replay_version`` (every insert touches the
    conversation), so the next read sees a changed version, invalidates the
    cached snapshot, and full-rebuilds to pick the new parts up.
    """
    monkeypatch.setattr(
        history_rebuilder,
        "get_current_tenant",
        lambda: "tenant-a",
    )

    initial = [_part(1, "user", "hello"), _part(2, "agent_text", "hi", call_id="a1")]
    with_new = initial + [_part(3, "user", "follow-up")]

    get_parts = AsyncMock(side_effect=[initial, with_new])
    # Version bumps from 1 -> 2 because part p3 was inserted between reads.
    get_conversation = AsyncMock(side_effect=[SimpleNamespace(replay_version=1), SimpleNamespace(replay_version=2)])
    with (
        patch("framework.services.conversation_service.ConversationService.get_conversation_parts", new=get_parts),
        patch("framework.services.conversation_service.ConversationService.get_conversation", new=get_conversation),
    ):
        first = await history_rebuilder.rebuild("conv-1")
        assert len(first) == 2
        second = await history_rebuilder.rebuild("conv-1")

    assert len(second) == 3
    # Both reads take the full (min_seq=None) path: the first is a cache miss,
    # the second is a version-invalidated full rebuild — never a delta query.
    assert [call.kwargs.get("min_seq") for call in get_parts.await_args_list] == [None, None]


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
async def test_cache_keys_are_timezone_scoped(monkeypatch):
    monkeypatch.setattr(history_rebuilder, "get_current_tenant", lambda: "tenant-a")

    parts = [_part(1, "user", "hello")]

    get_parts = AsyncMock(return_value=parts)
    with patch(
        "framework.services.conversation_service.ConversationService.get_conversation_parts",
        new=get_parts,
    ):
        await history_rebuilder.rebuild("conv-1", user_timezone="America/New_York")
        await history_rebuilder.rebuild("conv-1", user_timezone="Europe/London")

    cached_ny = await history_rebuilder._history_cache.get("tenant-a:conv-1:tz:America/New_York")
    cached_london = await history_rebuilder._history_cache.get("tenant-a:conv-1:tz:Europe/London")
    assert isinstance(cached_ny, dict)
    assert isinstance(cached_london, dict)


@pytest.mark.asyncio
async def test_background_cache_write_serializes_history_payload(monkeypatch, _isolate_history_cache):
    """The Redis payload written on a full rebuild must stay JSON-shaped and
    carry the rebuilt history + replay_version (no raw parts)."""

    class CaptureRedis:
        def __init__(self) -> None:
            self.payload: str | None = None

        async def get(self, key):  # noqa: ANN001, ARG002
            return None

        async def set(self, key, payload, ex=None):  # noqa: ANN001, ARG002
            self.payload = payload

    cache = _isolate_history_cache
    redis = CaptureRedis()
    cache._redis = redis
    cache._redis_checked = True

    monkeypatch.setattr(history_rebuilder, "get_current_tenant", lambda: "tenant-a")
    parts = [_part(1, "user", "hello"), _part(2, "agent_text", "hi", call_id="a1")]

    with patch(
        "framework.services.conversation_service.ConversationService.get_conversation_parts",
        new=AsyncMock(return_value=parts),
    ):
        await history_rebuilder.rebuild("conv-1")
        # The Redis write is fire-and-forget; drain it before asserting.
        await drain_background_tasks()

    assert redis.payload is not None
    payload = json.loads(redis.payload)
    assert payload["replay_version"] == 1
    assert payload["schema_version"] == history_rebuilder._HISTORY_CACHE_SCHEMA_VERSION
    assert "parts" not in payload
    assert [msg["role"] for msg in payload["history"]] == ["user", "assistant"]


@pytest.mark.asyncio
async def test_root_rebuild_replays_tool_turn_without_agent_text_anchor(monkeypatch):
    monkeypatch.setattr(history_rebuilder, "get_current_tenant", lambda: "tenant-a")

    parts = [
        ConversationPartData(id="u1", conversation_id="conv-1", part_type="user", seq=1, content="look this up"),
        ConversationPartData(
            id="tr1",
            conversation_id="conv-1",
            part_type="tool_request",
            seq=2,
            call_id="tool_1",
            parent_call_id="root_1",
            root_call_id="root_1",
            tool_name="lookup",
            input_data={"query": "x"},
            status="running",
        ),
        ConversationPartData(
            id="tr1__response",
            conversation_id="conv-1",
            part_type="tool_response",
            seq=3,
            call_id="tool_1",
            parent_call_id="root_1",
            root_call_id="root_1",
            tool_name="lookup",
            output_data={"answer": "ok"},
            status="completed",
        ),
    ]

    with patch(
        "framework.services.conversation_service.ConversationService.get_conversation_parts",
        new=AsyncMock(return_value=parts),
    ):
        history = await history_rebuilder.rebuild("conv-1")

    assert [message.get("role") for message in history] == [MessageRole.USER, MessageRole.ASSISTANT, MessageRole.TOOL]
    assert history[1]["tool_calls"][0]["id"] == "tool_1"
    assert history[1]["tool_calls"][0]["function"]["name"] == "lookup"
    assert json.loads(history[2]["content"]) == {"answer": "ok"}


@pytest.mark.asyncio
async def test_root_rebuild_empty_completed_result_serializes_value_not_no_output(monkeypatch):
    # An empty ``cached_tool_result`` falls through to ``output_data``, and an
    # empty-but-completed ``output_data={}`` is a valid result, not an absence.
    # It must serialize to ``{}`` (matching the sub-agent scope), never the
    # literal ``"No output"`` placeholder — the gate is ``is not None``.
    monkeypatch.setattr(history_rebuilder, "get_current_tenant", lambda: "tenant-a")

    parts = [
        _part(1, "user", "look this up"),
        _part(
            2,
            "tool_request",
            "",
            call_id="tool_1",
            parent_call_id="root_1",
            root_call_id="root_1",
            tool_name="lookup",
            input_data={"query": "x"},
            status="running",
        ),
        _part(
            3,
            "tool_response",
            "",
            call_id="tool_1",
            parent_call_id="root_1",
            root_call_id="root_1",
            tool_name="lookup",
            output_data={},
            extra_metadata={"cached_tool_result": {}},
            status="completed",
        ),
    ]

    with patch(
        "framework.services.conversation_service.ConversationService.get_conversation_parts",
        new=AsyncMock(return_value=parts),
    ):
        history = await history_rebuilder.rebuild("conv-1")

    assert [message.get("role") for message in history] == [MessageRole.USER, MessageRole.ASSISTANT, MessageRole.TOOL]
    assert history[1]["tool_calls"][0]["id"] == "tool_1"
    assert history[2]["content"] != "No output"
    assert json.loads(history[2]["content"]) == {}


@pytest.mark.asyncio
async def test_root_rebuild_empty_cached_tool_result_falls_back_to_output_data(monkeypatch):
    monkeypatch.setattr(history_rebuilder, "get_current_tenant", lambda: "tenant-a")

    parts = [
        _part(1, "user", "look this up"),
        _part(
            2,
            "tool_request",
            "",
            call_id="tool_1",
            parent_call_id="root_1",
            root_call_id="root_1",
            tool_name="lookup",
            input_data={"query": "会议👍"},
            status="running",
        ),
        _part(
            3,
            "tool_response",
            "",
            call_id="tool_1",
            parent_call_id="root_1",
            root_call_id="root_1",
            tool_name="lookup",
            output_data={"answer": "ok"},
            extra_metadata={"cached_tool_result": {}},
            status="completed",
        ),
    ]

    with patch(
        "framework.services.conversation_service.ConversationService.get_conversation_parts",
        new=AsyncMock(return_value=parts),
    ):
        history = await history_rebuilder.rebuild("conv-1")

    assert [message.get("role") for message in history] == [MessageRole.USER, MessageRole.ASSISTANT, MessageRole.TOOL]
    assert history[1]["tool_calls"][0]["id"] == "tool_1"
    arguments = history[1]["tool_calls"][0]["function"]["arguments"]
    assert "\\u" not in arguments
    assert json.loads(arguments) == {"query": "会议👍"}
    assert json.loads(history[2]["content"]) == {"answer": "ok"}


@pytest.mark.asyncio
async def test_root_rebuild_large_tool_result_uses_typed_truncated_payload(monkeypatch):
    monkeypatch.setattr(history_rebuilder, "get_current_tenant", lambda: "tenant-a")

    parts = [
        _part(1, "user", "list records"),
        _part(
            2,
            "tool_request",
            "",
            call_id="tool_1",
            parent_call_id="root_1",
            root_call_id="root_1",
            tool_name="lookup",
            input_data={"query": "records"},
            status="running",
        ),
        _part(
            3,
            "tool_response",
            "",
            call_id="tool_1",
            parent_call_id="root_1",
            root_call_id="root_1",
            tool_name="lookup",
            output_data={"records": [{"id": f"rec_{index}", "description": "x" * 80} for index in range(100)]},
            status="completed",
        ),
    ]

    with monkeypatch.context() as budget_patch:
        budget_patch.setattr(result_serialization, "MAX_TOOL_HISTORY_RESULT_CHARS", 2000)
        budget_patch.setattr(result_serialization, "HISTORY_RESULT_BUDGET_CHARS", 1000)
        budget_patch.setattr(result_serialization, "HISTORY_RESULT_PREVIEW_CHARS", 300)
        with patch(
            "framework.services.conversation_service.ConversationService.get_conversation_parts",
            new=AsyncMock(return_value=parts),
        ):
            history = await history_rebuilder.rebuild("conv-1")

    decoded = json.loads(history[2]["content"])

    assert decoded["tool_result_type"] == "tool_result_truncated_preview"
    assert decoded["tool_result_schema_version"] == 1
    assert decoded["tool_result_truncated"] is True
    assert decoded["retrieval"] == {
        "tool": "get_cached_result",
        "source": "tool_response",
        "tool_call_id": "tool_1",
    }
    assert decoded["preview"]["records"]["total_items"] == 100


def _rebuild_sync(parts: list) -> list[dict[str, Any]]:
    return history_rebuilder._HistoryRebuilder("conv-1", None, parts).run()


def test_rebuild_pairs_tool_request_with_later_response():
    """Critical edge case: a ``tool_request`` row (status='running') is
    followed by its ``tool_response`` later in the same part set. The
    rebuilder must pair them — the final history shows the completed tool
    result, NOT the 'running' placeholder.
    """
    # tool_request first (still running), response + follow-up text after.
    parts = [
        ConversationPartData(id="u1", conversation_id="conv-1", part_type="user", seq=1, content="do it"),
        ConversationPartData(
            id="a1",
            conversation_id="conv-1",
            part_type="agent_text",
            seq=2,
            content="",
            call_id="ac1",
        ),
        ConversationPartData(
            id="tr1",
            conversation_id="conv-1",
            part_type="tool_request",
            seq=3,
            call_id="tc1",
            parent_call_id="ac1",
            tool_name="do_thing",
            input_data={"arg": 1},
            status="running",
        ),
        # Tool response + follow-up agent text arrive after the request row.
        ConversationPartData(
            id="tr1__response",
            conversation_id="conv-1",
            part_type="tool_response",
            seq=4,
            call_id="tc1",
            parent_call_id="ac1",
            tool_name="do_thing",
            output_data={"result": "done"},
            status="completed",
        ),
        ConversationPartData(
            id="a1b",
            conversation_id="conv-1",
            part_type="agent_text",
            seq=5,
            content="all set",
            call_id="ac1",
        ),
    ]

    history = _rebuild_sync(parts)

    # The tool result should be the completed output_data, not a running placeholder
    tool_msgs = [m for m in history if m.get("role") in ("tool", MessageRole.TOOL)]
    assert len(tool_msgs) == 1, f"expected 1 tool message, got {len(tool_msgs)}: {history}"
    assert "done" in tool_msgs[0]["content"], f"expected completed tool output, got: {tool_msgs[0]['content']}"
    assert "running" not in tool_msgs[0]["content"]


@pytest.mark.asyncio
async def test_legacy_cache_snapshot_ignored_when_replay_semantics_change(monkeypatch):
    """Old-shape snapshots (raw-parts / max_seq schema v2) are invalidated by
    the bumped schema version so old reasoning-bearing histories do not replay.
    """
    monkeypatch.setattr(history_rebuilder, "get_current_tenant", lambda: "tenant-a")

    await history_rebuilder._history_cache.set(
        "tenant-a:conv-1:tz:UTC",
        {
            "schema_version": 2,
            "replay_version": 1,
            "history": [
                {"role": "user", "content": "What is 2+2?"},
                {"role": "assistant", "content": "Simple arithmetic.\n\nFour."},
            ],
            "max_seq": 2,
        },
    )

    full_parts = [
        ConversationPartData(id="u1", conversation_id="conv-1", part_type="user", seq=1, content="What is 2+2?"),
        ConversationPartData(
            id="r1",
            conversation_id="conv-1",
            part_type="agent_reasoning",
            seq=2,
            content="Simple arithmetic.",
            call_id="a1",
        ),
        ConversationPartData(
            id="a1",
            conversation_id="conv-1",
            part_type="agent_text",
            seq=3,
            content="Four.",
            call_id="a1",
        ),
    ]
    calls: list[int | None] = []

    async def _get_parts(conversation_id, *, limit=None, min_seq=None):  # noqa: ARG001
        calls.append(min_seq)
        return full_parts

    with patch(
        "framework.services.conversation_service.ConversationService.get_conversation_parts",
        new=_get_parts,
    ):
        result = await history_rebuilder.rebuild("conv-1")

    assert calls == [None]
    assert len(result) == 2
    assert result[1]["role"] == MessageRole.ASSISTANT
    assert result[1]["content"] == "Four."
    cached = await history_rebuilder._history_cache.get("tenant-a:conv-1:tz:UTC")
    assert cached["schema_version"] == history_rebuilder._HISTORY_CACHE_SCHEMA_VERSION


@pytest.mark.asyncio
async def test_empty_first_rebuild_then_new_parts_full_rebuilds(monkeypatch):
    """A conversation whose first rebuild returned no parts caches nothing
    (empty history is never cached). On the next call, parts have been written
    and the version changed, so the read full-rebuilds and picks them up.
    """
    monkeypatch.setattr(history_rebuilder, "get_current_tenant", lambda: "tenant-a")

    call_log: list[int | None] = []

    async def _get_parts(conversation_id, *, limit=None, min_seq=None):  # noqa: ARG001
        call_log.append(min_seq)
        # First call: empty conversation
        if len(call_log) == 1:
            return []
        # Second call: parts have been written
        return [_part(1, "user", "first message")]

    # Empty conversation reads at v0; the inserted part bumps it to v1.
    get_conversation = AsyncMock(side_effect=[SimpleNamespace(replay_version=0), SimpleNamespace(replay_version=1)])
    with (
        patch("framework.services.conversation_service.ConversationService.get_conversation_parts", new=_get_parts),
        patch("framework.services.conversation_service.ConversationService.get_conversation", new=get_conversation),
    ):
        first = await history_rebuilder.rebuild("conv-1")
        assert first == []

        second = await history_rebuilder.rebuild("conv-1")
        assert len(second) == 1
        assert second[0]["content"] == "first message"

    # Both reads take the full (min_seq=None) path.
    assert call_log == [None, None]


@pytest.mark.asyncio
async def test_rebuild_replays_user_cancellation_system_event_as_user_role(monkeypatch):
    """Smoke test: a ``user_cancellation`` system_event written by the cancel
    endpoint must surface in rebuilt history so the agent's next turn sees it.

    History rebuilder routes ``SYSTEM_EVENT_PART_TYPES`` through the user-role
    replay path (see ``framework/agents/history_rebuilder.py:486``). The
    cancellation event content is wrapped in the canonical
    ``<system_events><user_cancellation>`` envelope so
    ``conversation_memory._is_system_event_message`` distinguishes it from a
    real user turn during pruning/summarization.
    """
    monkeypatch.setattr(history_rebuilder, "get_current_tenant", lambda: "tenant-a")

    cancellation_content = system_event_block(
        "user_cancellation",
        "User cancelled the in-flight execution at 2026-05-14T12:00:00. Cancelled call IDs: call_root_1.",
    )
    parts = [
        _part(1, "user", "do the thing"),
        _part(2, "agent_text", "working on it", call_id="call_root_1"),
        _part(
            3,
            "system_event",
            cancellation_content,
        ),
    ]

    with patch(
        "framework.services.conversation_service.ConversationService.get_conversation_parts",
        new_callable=AsyncMock,
        return_value=parts,
    ):
        history = await history_rebuilder.rebuild("conv-cancel")

    cancellation_msgs = [msg for msg in history if "<user_cancellation>" in (msg.get("content") or "")]
    assert len(cancellation_msgs) == 1
    # Use ``MessageRole.USER`` directly (not just the equivalent string
    # ``"user"``) so this regression breaks immediately if the rebuilder ever
    # routes ``SYSTEM_EVENT_PART_TYPES`` through a different role enum value.
    assert cancellation_msgs[0]["role"] == MessageRole.USER
    content = cancellation_msgs[0]["content"]
    assert "<system_events>" in content
    assert "</system_events>" in content
    # The LLM-visible content must not include the auth0 sub — it lives only
    # on ``extra_metadata.triggered_by_user_id`` for auditing.
    assert "auth0|" not in content
    assert "User cancelled the in-flight" in content
    assert "call_root_1" in content


@pytest.mark.asyncio
async def test_rebuild_filters_hidden_compaction_context_marker(monkeypatch):
    monkeypatch.setattr(history_rebuilder, "get_current_tenant", lambda: "tenant-a")
    warnings: list[dict[str, Any]] = []

    def _capture_warning(message, *args, **kwargs):
        warnings.append({"message": message, **kwargs})

    monkeypatch.setattr(history_rebuilder.logger, "warning", _capture_warning)

    parts = [
        _part(1, "user", "start"),
        _part(
            2,
            "system_event",
            system_event_block("history_compacted", "use search_past_conversations"),
            extra_metadata={"show_in_timeline": False},
        ),
        _part(
            3,
            "system_event",
            system_event_block("history_compacted_visible", "Compacted 5 earlier messages into a summary"),
            extra_metadata={"show_in_timeline": True},
        ),
        _part(
            4,
            "system_event",
            system_event_block("history_compacted", "use search_past_conversations"),
            extra_metadata={"show_in_timeline": False},
        ),
        _part(
            5,
            "system_event",
            system_event_block("history_compacted_visible", "Compacted 9 earlier messages into a summary"),
            extra_metadata={"show_in_timeline": True},
        ),
        _part(
            6,
            "system_event",
            system_event_block("history_compacted_visible", "Visible marker with hidden timeline metadata"),
            extra_metadata={"show_in_timeline": False},
        ),
        _part(
            7,
            "system_event",
            system_event_block("history_compacted_v2", "Unknown hidden compaction variant"),
            extra_metadata={"show_in_timeline": False, "trigger_type": "history_compaction"},
        ),
    ]

    with patch(
        "framework.services.conversation_service.ConversationService.get_conversation_parts",
        new_callable=AsyncMock,
        return_value=parts,
    ):
        history = await history_rebuilder.rebuild("conv-compacted")

    rendered = "\n".join(msg["content"] for msg in history)
    visible_markers = [msg for msg in history if "<history_compacted_visible>" in (msg.get("content") or "")]
    unknown_markers = [msg for msg in history if "<history_compacted_v2>" in (msg.get("content") or "")]
    hidden_markers = [msg for msg in history if "<history_compacted>" in (msg.get("content") or "")]
    assert len(visible_markers) == 3
    assert "Visible marker with hidden timeline metadata" in visible_markers[-1]["content"]
    assert len(unknown_markers) == 1
    assert hidden_markers == []
    assert all(msg["role"] == MessageRole.USER for msg in [*visible_markers, *unknown_markers])
    assert warnings == [
        {
            "message": "Hidden history compaction system event has unknown block name; replaying to LLM history",
            "data": {
                "part_id": "p7",
                "part_type": "system_event",
                "inner_block_name": "history_compacted_v2",
            },
        }
    ]
    assert "search_past_conversations" not in rendered
    assert "<history_compacted>" not in rendered


@pytest.mark.asyncio
async def test_message_role_enum_roundtrips_through_json_as_string():
    """``MessageRole`` subclasses ``str``, so json.dumps emits the value
    directly. This guards against a future refactor that might break the
    string-enum inheritance and silently regress our cache's round-trip.
    """
    snapshot = {
        "schema_version": history_rebuilder._HISTORY_CACHE_SCHEMA_VERSION,
        "history": [
            {"role": MessageRole.USER, "content": "hello", SEQ_KEY: 1},
            {"role": MessageRole.ASSISTANT, "content": "hi", SEQ_KEY: 2},
        ],
        "replay_version": 2,
    }

    serialized = json.dumps(snapshot, default=str)
    roundtripped = json.loads(serialized)

    assert roundtripped["history"][0]["role"] == "user"
    assert roundtripped["history"][1]["role"] == "assistant"
    assert roundtripped["replay_version"] == 2
