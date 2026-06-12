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

from datetime import datetime, timezone
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from config import settings as config_settings
from framework.agents import history_rebuilder
from framework.database.base import ConversationPartData
from framework.models.enums import MessageRole
from framework.prompts.system_context import system_event_block
from framework.tools import result_serialization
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
    assert cached["max_seq"] == 2
    assert len(cached["history"]) == 2


@pytest.mark.asyncio
async def test_rebuild_hit_returns_cached_without_full_rebuild(monkeypatch):
    monkeypatch.setattr(
        history_rebuilder,
        "get_current_tenant",
        lambda: "tenant-a",
    )

    parts = [_part(1, "user", "hello"), _part(2, "agent_text", "hi", call_id="a1")]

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
async def test_rebuild_invalidates_same_seq_cache_when_replay_version_changes(monkeypatch):
    monkeypatch.setattr(history_rebuilder, "get_current_tenant", lambda: "tenant-a")

    stale = [_part(1, "agent_text", "stale", call_id="a1")]
    fresh = [_part(1, "agent_text", "fresh", call_id="a1")]

    get_parts = AsyncMock(side_effect=[stale, fresh])
    get_conversation = AsyncMock(
        side_effect=[
            SimpleNamespace(replay_version=1),
            SimpleNamespace(replay_version=1),
            SimpleNamespace(replay_version=2),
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
    assert first == [
        {"role": "user", "content": "delegated question"},
        {"role": "assistant", "content": "delegated answer"},
    ]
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

    assert result == [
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
    get_conversation = AsyncMock(
        side_effect=[
            SimpleNamespace(replay_version=1),
            SimpleNamespace(replay_version=1),
            SimpleNamespace(replay_version=2),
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
    monkeypatch.setattr(
        history_rebuilder,
        "get_current_tenant",
        lambda: "tenant-a",
    )

    initial = [_part(1, "user", "hello"), _part(2, "agent_text", "hi", call_id="a1")]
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
async def test_background_cache_write_serializes_model_prefixes(monkeypatch, _isolate_history_cache):
    """Local cache entries keep raw models, but Redis payloads must stay JSON-shaped."""

    class CaptureRedis:
        def __init__(self) -> None:
            self.payload: str | None = None

        async def set(self, key, payload, ex=None):  # noqa: ANN001, ARG002
            self.payload = payload

    cache = _isolate_history_cache
    redis = CaptureRedis()
    cache._redis = redis
    cache._redis_checked = True

    monkeypatch.setattr(history_rebuilder, "get_current_tenant", lambda: "tenant-a")
    prefix_part = ConversationPartData(id="p1", conversation_id="conv-1", part_type="user", seq=1, content="hello")
    delta_part = ConversationPartData(id="p2", conversation_id="conv-1", part_type="user", seq=2, content="again")

    await history_rebuilder._write_cache_snapshot(
        "tenant-a:conv-1:tz:UTC",
        [prefix_part, delta_part],
        [{"role": "user", "content": "hello"}, {"role": "user", "content": "again"}],
        [1, 2],
        replay_version=7,
        serialized_prefix=[prefix_part],
        serialized_prefix_count=1,
    )

    assert redis.payload is not None
    payload = json.loads(redis.payload)
    assert payload["replay_version"] == 7
    assert [part["id"] for part in payload["parts"]] == ["p1", "p2"]


@pytest.mark.asyncio
async def test_merge_path_skips_full_requery_when_parts_are_cached(monkeypatch):
    """When raw ``ConversationPartData`` rows are cached, a second call
    with new deltas should merge cached + delta and rebuild locally —
    the second DB query (full re-fetch) must never fire.
    """
    monkeypatch.setattr(history_rebuilder, "get_current_tenant", lambda: "tenant-a")

    def _pdata(seq: int, content: str) -> ConversationPartData:
        return ConversationPartData(
            id=f"p{seq}",
            conversation_id="conv-1",
            part_type="user",
            seq=seq,
            content=content,
        )

    initial = [_pdata(1, "hello"), _pdata(2, "second")]
    delta = [_pdata(3, "follow-up")]

    calls: list[dict[str, Any]] = []

    async def _get_parts(conversation_id, *, limit=None, min_seq=None):  # noqa: ARG001
        calls.append({"min_seq": min_seq})
        if min_seq is None:
            return initial
        if min_seq == 2:
            return delta
        return []

    with patch(
        "framework.services.conversation_service.ConversationService.get_conversation_parts",
        new=_get_parts,
    ):
        first = await history_rebuilder.rebuild("conv-1")
        assert len(first) == 2

        # Second call: should hit cache, run one delta query (min_seq=2),
        # merge cached+delta, rebuild locally, and NOT re-query full list.
        second = await history_rebuilder.rebuild("conv-1")
        assert len(second) == 3

    # Expect exactly 2 DB calls: first rebuild (min_seq=None) + delta (min_seq=2).
    # The old code would have issued a THIRD call with min_seq=None to re-fetch
    # the full list when the delta was non-empty.
    assert len(calls) == 2, f"expected 2 DB calls, got {len(calls)}: {calls}"
    assert calls[0]["min_seq"] is None
    assert calls[1]["min_seq"] == 2


def _realistic_parts_sequence() -> list:
    """Build a non-trivial conversation across multiple turns:

    turn 1: user → assistant
    turn 2: user → assistant with tool call → tool result → assistant text
    turn 3: user → assistant

    Exercises tool_request/tool_response pairing, multi-turn alternation,
    and agent-text fusion.
    """

    def _p(**kw) -> ConversationPartData:
        defaults = {"conversation_id": "conv-1"}
        defaults.update(kw)
        return ConversationPartData(**defaults)

    return [
        # turn 1
        _p(id="u1", part_type="user", seq=1, content="what's the weather?"),
        _p(id="a1", part_type="agent_text", seq=2, content="let me check", call_id="ac1"),
        # turn 2
        _p(id="u2", part_type="user", seq=3, content="how about tomorrow?"),
        _p(
            id="tr1",
            part_type="tool_request",
            seq=4,
            call_id="tc1",
            parent_call_id="ac2",
            tool_name="get_weather",
            input_data={"date": "tomorrow"},
            status="running",
        ),
        _p(
            id="tr1__response",
            part_type="tool_response",
            seq=5,
            call_id="tc1",
            parent_call_id="ac2",
            tool_name="get_weather",
            output_data={"forecast": "sunny"},
            status="completed",
        ),
        _p(id="a2", part_type="agent_text", seq=6, content="sunny tomorrow", call_id="ac2"),
        # turn 3
        _p(id="u3", part_type="user", seq=7, content="thanks"),
        _p(id="a3", part_type="agent_text", seq=8, content="you're welcome", call_id="ac3"),
    ]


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
async def test_root_rebuild_empty_cached_tool_result_uses_no_output(monkeypatch):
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
    assert history[2]["content"] == "No output"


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


@pytest.mark.asyncio
async def test_merge_path_output_matches_full_rebuild(monkeypatch):
    """CORRECTNESS INVARIANT: the merged (cached + delta) rebuild must
    produce byte-identical history and seq_map to a fresh full rebuild
    on the same combined part set. This is the safety guarantee that
    justifies the perf optimization — if the outputs diverge, the
    optimization is a bug.
    """
    monkeypatch.setattr(history_rebuilder, "get_current_tenant", lambda: "tenant-a")

    all_parts = _realistic_parts_sequence()
    split = 5  # cache has parts 1..5, delta has 6..8
    initial = all_parts[:split]
    delta = all_parts[split:]
    initial_max_seq = max(p.seq for p in initial)

    call_log: list[int | None] = []

    async def _get_parts(conversation_id, *, limit=None, min_seq=None):  # noqa: ARG001
        call_log.append(min_seq)
        if min_seq is None:
            return initial
        if min_seq == initial_max_seq:
            return delta
        return []

    with patch(
        "framework.services.conversation_service.ConversationService.get_conversation_parts",
        new=_get_parts,
    ):
        # 1st rebuild populates the cache from ``initial``
        first_history, first_seq_map = await history_rebuilder.rebuild("conv-1", include_seq_map=True)
        # 2nd rebuild hits cache + delta → merge path
        merged_history, merged_seq_map = await history_rebuilder.rebuild("conv-1", include_seq_map=True)

    # Now compute the "ground truth" via a fresh rebuild on the full set.
    # Use an explicit min_seq rather than a different tenant key so Redis-backed
    # CI cannot observe a delayed background write from the merge-path setup.
    monkeypatch.setattr(history_rebuilder, "get_current_tenant", lambda: "tenant-b")

    async def _get_all(conversation_id, *, limit=None, min_seq=None):  # noqa: ARG001
        return all_parts

    with patch(
        "framework.services.conversation_service.ConversationService.get_conversation_parts",
        new=_get_all,
    ):
        truth_history, truth_seq_map = await history_rebuilder.rebuild("conv-1", include_seq_map=True, min_seq=0)

    assert merged_history == truth_history, (
        f"Merge-path history diverges from full-rebuild history:\n  merged: {merged_history}\n  truth:  {truth_history}"
    )
    assert merged_seq_map == truth_seq_map, (
        f"Merge-path seq_map diverges from full-rebuild seq_map:\n  merged: {merged_seq_map}\n  truth:  {truth_seq_map}"
    )
    # Sanity: merge path hit the cache + delta, not the full-requery path
    assert call_log == [None, initial_max_seq], f"unexpected DB calls: {call_log}"


@pytest.mark.asyncio
async def test_merge_handles_tool_request_response_across_cache_boundary(monkeypatch):
    """Critical edge case: a tool_request row was cached at request time
    (status='running'), and the tool_response arrives in the delta. The
    rebuilder must pair them correctly — the final history should show
    the completed tool result, NOT the 'running' placeholder.
    """
    monkeypatch.setattr(history_rebuilder, "get_current_tenant", lambda: "tenant-a")

    # Initial state: user + agent-with-tool-call, tool still running
    initial = [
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
    ]
    # Delta: tool response + follow-up agent text
    delta = [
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

    async def _get_parts(conversation_id, *, limit=None, min_seq=None):  # noqa: ARG001
        if min_seq is None:
            return initial
        if min_seq == 3:
            return delta
        return []

    with patch(
        "framework.services.conversation_service.ConversationService.get_conversation_parts",
        new=_get_parts,
    ):
        await history_rebuilder.rebuild("conv-1")  # prime cache
        merged = await history_rebuilder.rebuild("conv-1")  # merge path

    # The tool result should be the completed output_data, not a running placeholder
    tool_msgs = [m for m in merged if m.get("role") in ("tool", MessageRole.TOOL)]
    assert len(tool_msgs) == 1, f"expected 1 tool message, got {len(tool_msgs)}: {merged}"
    assert "done" in tool_msgs[0]["content"], f"expected completed tool output, got: {tool_msgs[0]['content']}"
    assert "running" not in tool_msgs[0]["content"]


@pytest.mark.asyncio
async def test_merge_path_updates_cache_for_subsequent_calls(monkeypatch):
    """After a merge-path rebuild, the cache must be updated with the
    new max_seq + merged parts so a third call starts from there.
    """
    monkeypatch.setattr(history_rebuilder, "get_current_tenant", lambda: "tenant-a")

    def _pdata(seq: int, content: str) -> ConversationPartData:
        return ConversationPartData(
            id=f"p{seq}",
            conversation_id="conv-1",
            part_type="user",
            seq=seq,
            content=content,
        )

    parts_by_call: list[list[ConversationPartData]] = [
        [_pdata(1, "first")],
        [_pdata(2, "second")],  # delta at call 2
        [_pdata(3, "third")],  # delta at call 3
    ]
    calls: list[int | None] = []

    async def _get_parts(conversation_id, *, limit=None, min_seq=None):  # noqa: ARG001
        calls.append(min_seq)
        # First call: full rebuild
        if min_seq is None:
            return parts_by_call[0]
        # Subsequent calls return the delta keyed on min_seq
        if min_seq == 1:
            return parts_by_call[1]
        if min_seq == 2:
            return parts_by_call[2]
        return []

    with patch(
        "framework.services.conversation_service.ConversationService.get_conversation_parts",
        new=_get_parts,
    ):
        await history_rebuilder.rebuild("conv-1")  # cache has [p1]
        await history_rebuilder.rebuild("conv-1")  # merge p1 + p2 → cache has [p1,p2]
        third = await history_rebuilder.rebuild("conv-1")  # merge p1+p2 + p3 → [p1,p2,p3]

    assert len(third) == 3
    assert [m["content"] for m in third] == ["first", "second", "third"]
    # 3 DB calls total: initial + delta + delta — never a full re-query
    assert calls == [None, 1, 2], f"unexpected DB call sequence: {calls}"


@pytest.mark.asyncio
async def test_current_cache_format_without_parts_falls_back_to_full_requery(monkeypatch):
    """If a current-schema entry lacks raw parts, use it only for the delta
    check, then fall back to the full-requery path.
    """
    monkeypatch.setattr(history_rebuilder, "get_current_tenant", lambda: "tenant-a")

    # Manually write an old-format entry (no "parts" key)
    await history_rebuilder._history_cache.set(
        "tenant-a:conv-1:tz:UTC",
        {
            "schema_version": history_rebuilder._HISTORY_CACHE_SCHEMA_VERSION,
            "history": [{"role": "user", "content": "stale"}],
            "seq_map": [1],
            "max_seq": 1,
        },
    )

    full_parts = [
        ConversationPartData(id="p1", conversation_id="conv-1", part_type="user", seq=1, content="stale"),
        ConversationPartData(id="p2", conversation_id="conv-1", part_type="user", seq=2, content="fresh"),
    ]
    calls: list[int | None] = []

    async def _get_parts(conversation_id, *, limit=None, min_seq=None):  # noqa: ARG001
        calls.append(min_seq)
        if min_seq == 1:
            # Delta query returns one new part
            return [full_parts[1]]
        # Full re-query returns everything
        return full_parts

    with patch(
        "framework.services.conversation_service.ConversationService.get_conversation_parts",
        new=_get_parts,
    ):
        result = await history_rebuilder.rebuild("conv-1")

    assert len(result) == 2
    assert [m["content"] for m in result] == ["stale", "fresh"]
    # Old cache format → no merge path available → full re-query fires
    assert calls == [1, None], f"expected delta + full re-query, got: {calls}"


@pytest.mark.asyncio
async def test_legacy_cache_snapshot_ignored_when_replay_semantics_change(monkeypatch):
    """Legacy snapshots are ignored so old reasoning-bearing histories do not replay."""
    monkeypatch.setattr(history_rebuilder, "get_current_tenant", lambda: "tenant-a")

    await history_rebuilder._history_cache.set(
        "tenant-a:conv-1:tz:UTC",
        {
            "history": [
                {"role": "user", "content": "What is 2+2?"},
                {"role": "assistant", "content": "Simple arithmetic.\n\nFour."},
            ],
            "seq_map": [1, 2],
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
async def test_corrupt_cached_parts_falls_back_to_full_requery(monkeypatch):
    """Defense: if a cached ``parts`` entry is corrupt (wrong shape, missing
    required field), the read path must not crash — it should skip the
    merge path and fall back to a full re-query.
    """
    monkeypatch.setattr(history_rebuilder, "get_current_tenant", lambda: "tenant-a")

    # Corrupt entry: "parts" has a dict missing required fields
    await history_rebuilder._history_cache.set(
        "tenant-a:conv-1:tz:UTC",
        {
            "schema_version": history_rebuilder._HISTORY_CACHE_SCHEMA_VERSION,
            "history": [{"role": "user", "content": "old"}],
            "seq_map": [1],
            "max_seq": 1,
            "parts": [{"part_id": "p1"}],  # missing required fields
        },
    )

    full_parts = [
        ConversationPartData(id="p1", conversation_id="conv-1", part_type="user", seq=1, content="old"),
        ConversationPartData(id="p2", conversation_id="conv-1", part_type="user", seq=2, content="new"),
    ]
    calls: list[int | None] = []

    async def _get_parts(conversation_id, *, limit=None, min_seq=None):  # noqa: ARG001
        calls.append(min_seq)
        if min_seq == 1:
            return [full_parts[1]]
        return full_parts

    with patch(
        "framework.services.conversation_service.ConversationService.get_conversation_parts",
        new=_get_parts,
    ):
        result = await history_rebuilder.rebuild("conv-1")

    assert len(result) == 2
    # Corrupt parts → merge skipped → full re-query fires
    assert calls == [1, None], f"expected delta + full re-query, got: {calls}"


@pytest.mark.asyncio
async def test_conversation_part_data_roundtrips_through_json(monkeypatch):
    """``ConversationPartData.model_dump(mode="json")`` → json.dumps →
    json.loads → ``ConversationPartData.model_validate`` must preserve
    every field the rebuilder reads. A datetime field that fails to
    round-trip would silently strip the part.
    """
    original = ConversationPartData(
        id="p1",
        conversation_id="conv-1",
        part_type="tool_request",
        seq=42,
        content="some text",
        call_id="tc1",
        parent_call_id="ac1",
        root_call_id="ac1",
        tool_name="do_thing",
        input_data={"nested": {"key": "value"}},
        output_data={"result": [1, 2, 3]},
        error_info=None,
        status="completed",
        started_at=datetime(2026, 4, 16, 12, 0, 0, tzinfo=timezone.utc),
        completed_at=datetime(2026, 4, 16, 12, 0, 1, tzinfo=timezone.utc),
        duration_ms=1000,
        display_metadata={"icon": "bolt"},
        extra_metadata={"cached_tool_result": {"summary": "ok"}},
    )

    # Round-trip through the exact path SharedCache uses
    serialized = json.dumps(original.model_dump(mode="json"), default=str)
    restored_dict = json.loads(serialized)
    restored = ConversationPartData.model_validate(restored_dict)

    # Core fields the rebuilder reads
    assert restored.id == original.id
    assert restored.part_type == original.part_type
    assert restored.seq == original.seq
    assert restored.call_id == original.call_id
    assert restored.parent_call_id == original.parent_call_id
    assert restored.tool_name == original.tool_name
    assert restored.content == original.content
    assert restored.status == original.status
    assert restored.input_data == original.input_data
    assert restored.output_data == original.output_data
    assert restored.extra_metadata == original.extra_metadata


@pytest.mark.asyncio
async def test_merge_handles_empty_initial_cache_with_only_new_parts(monkeypatch):
    """Edge case: a conversation where the first rebuild returned no
    parts (cache miss would just return empty history). On the next
    call with parts, we fall through to full rebuild via the miss path,
    not the merge path — no invalid state.
    """
    monkeypatch.setattr(history_rebuilder, "get_current_tenant", lambda: "tenant-a")

    call_log: list[int | None] = []

    async def _get_parts(conversation_id, *, limit=None, min_seq=None):  # noqa: ARG001
        call_log.append(min_seq)
        # First call: empty conversation
        if len(call_log) == 1:
            return []
        # Second call: parts have been written
        return [
            ConversationPartData(
                id="p1",
                conversation_id="conv-1",
                part_type="user",
                seq=1,
                content="first message",
            )
        ]

    with patch(
        "framework.services.conversation_service.ConversationService.get_conversation_parts",
        new=_get_parts,
    ):
        first = await history_rebuilder.rebuild("conv-1")
        assert first == []

        second = await history_rebuilder.rebuild("conv-1")
        assert len(second) == 1
        assert second[0]["content"] == "first message"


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
async def test_message_role_enum_roundtrips_through_json_as_string():
    """``MessageRole`` subclasses ``str``, so json.dumps emits the value
    directly. This guards against a future refactor that might break the
    string-enum inheritance and silently regress our cache's round-trip.
    """
    snapshot = {
        "schema_version": history_rebuilder._HISTORY_CACHE_SCHEMA_VERSION,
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
