"""Tests for the SharedCache migration in ``history_rebuilder``.

Covers:
- A rebuilt history is written through the shared cache
- A subsequent call at the same structural_version fetches only append deltas
- A subsequent call whose structural_version changed falls through to a full
  rebuild
- Cache keys are tenant-scoped so two tenants with the same conversation
  id never collide
- Roles stored as ``MessageRole`` round-trip through Redis-style JSON
  serialization as plain strings (the downstream contract already
  accepts both)
"""

from __future__ import annotations

from datetime import datetime
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from agentflow_core.agents.hydration_retention import replay_tool_result_evictions
from agentflow_core.config import settings as config_settings
from agentflow_core.context.message_roles import MessageRole
from agentflow_core.context.system_context import system_event_block
from agentflow_core.conversations import history_rebuilder
from agentflow_core.database.base import ConversationPartData, ConversationPartStatus, ConversationPartType
from agentflow_core.execution_contract import CACHED_TOOL_RESULT_KEY
from agentflow_core.model_requests.message_seq import SEQ_KEY, message_seq, strip_seq_keys
from agentflow_core.tool_results import response_content, result_serialization
from agentflow_core.tools.registry import tool_registry
from agentflow_core.utils import shared_cache
from agentflow_core.utils.async_tasks import drain_background_tasks


@pytest.fixture(autouse=True)
async def _isolate_history_cache(monkeypatch):
    """Empty the history caches around each test so state doesn't leak between tests.

    Also forces ``REDIS_URL`` to ``None`` so the SharedCache falls back
    to the in-process LRU. Without this, CI (which runs a real Redis)
    would persist cache entries across tests via the shared Redis
    namespace, poisoning later tests with earlier tests' data.
    """
    monkeypatch.setattr(config_settings.settings, "REDIS_URL", None, raising=False)

    caches = (history_rebuilder._history_cache, history_rebuilder._sub_agent_history_cache)
    for cache in caches:
        await cache.delete_prefix("")
    # Default the conversation lookup to a concrete structural_version so the cache
    # is actually consulted. A None structural_version (the production DB-error /
    # missing-row case) forces the full active-rows re-query and skips caching
    # entirely — tests that need that path or a changing version patch
    # ``ConversationService.get_history_cursor`` themselves, overriding this.
    monkeypatch.setattr(
        "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_history_cursor",
        AsyncMock(return_value=_conversation_versions(structural_version=1, append_seq=2)),
    )
    # One stable finished invocation, so scoped reads reach the history query
    # and a filled snapshot's finished set matches on the next read.
    monkeypatch.setattr(
        "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_finished_sub_agent_invocation_call_ids",
        AsyncMock(return_value=["call_finished"]),
    )
    yield
    for cache in caches:
        await cache.delete_prefix("")


def _conversation_versions(*, structural_version: int, append_seq: int | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        replay_version=append_seq if append_seq is not None else structural_version,
        append_seq=append_seq if append_seq is not None else structural_version,
        structural_version=structural_version,
    )


def _part(
    seq: int,
    part_type: ConversationPartType = "user",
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
    enrichment_data: dict[str, Any] | None = None,
    started_at: datetime | None = None,
    status: ConversationPartStatus | None = None,
) -> ConversationPartData:
    return ConversationPartData(
        conversation_id="conv-1",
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
        extra_metadata={} if extra_metadata is None else extra_metadata,
        enrichment_data=enrichment_data or {},
        started_at=started_at,
        status=status,
    )


def _sub_agent_part(
    seq: int,
    part_type: ConversationPartType,
    content: str,
    *,
    call_id: str | None = None,
    parent_call_id: str = "sub_call_1",
    started_at: datetime | None = None,
) -> ConversationPartData:
    return ConversationPartData(
        conversation_id="conv-1",
        id=f"sp{seq}",
        seq=seq,
        part_type=part_type,
        content=content,
        call_id=call_id,
        parent_call_id=parent_call_id,
        started_at=started_at,
        tool_name=None,
        input_data=None,
        output_data=None,
        error_info=None,
        extra_metadata={},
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

    assert response_content._retrieval_source_for_response_or_pending_request_part_or_none(part) == expected_source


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


async def test_rebuild_writes_through_cache_on_first_call(monkeypatch):
    monkeypatch.setattr(
        history_rebuilder,
        "get_tenant_id",
        lambda: "tenant-a",
    )

    parts = [_part(1, "user", "hello"), _part(2, "agent_text", "hi", call_id="a1")]

    with patch(
        "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_conversation_parts",
        new_callable=AsyncMock,
        return_value=parts,
    ):
        history = await history_rebuilder.rebuild("conv-1")

    assert len(history) == 2
    # Cache should now contain a snapshot for this tenant+conversation.
    cached = await history_rebuilder._history_cache.get("tenant-a:conv-1")
    assert isinstance(cached, dict)
    assert cached["schema_version"] == history_rebuilder._HISTORY_CACHE_SCHEMA_VERSION
    assert cached["structural_version"] == 1
    assert cached["max_seq"] == 2
    assert len(cached["history"]) == 2


async def test_invalidate_history_caches_removes_root_and_sub_agent_snapshots(monkeypatch):
    monkeypatch.setattr(history_rebuilder, "get_tenant_id", lambda: "tenant-a")
    history_rebuilder._history_cache.set_local("tenant-a:conv-1", {"history": ["root"]})
    history_rebuilder._sub_agent_history_cache.set_local(
        "tenant-a:conv-1:sub-agent:RecordsAgent:struct:1",
        {"history": ["sub-agent"]},
    )
    history_rebuilder._history_cache.set_local("tenant-a:conv-2", {"history": ["other"]})

    await history_rebuilder.invalidate_history_caches("conv-1")

    assert await history_rebuilder._history_cache.get("tenant-a:conv-1") is None
    assert (
        await history_rebuilder._sub_agent_history_cache.get("tenant-a:conv-1:sub-agent:RecordsAgent:struct:1") is None
    )
    assert await history_rebuilder._history_cache.get("tenant-a:conv-2") == {"history": ["other"]}


async def test_invalidate_history_caches_resolves_storage_tenant_without_contextvar(monkeypatch):
    """Deletion works wherever the delete itself works.

    Single-tenant and operational entrypoints never set the request ContextVar —
    ``get_database`` resolves their tenant from ``TENANT`` / local-dev
    ``DATABASE_URL`` instead. Invalidation resolves through the same chain, so
    a conversation deleted in that mode clears its snapshots rather than
    crashing the delete (this exact crash shipped to CI: every integration
    test that deleted a conversation died on the ContextVar-only guard).
    """
    monkeypatch.setattr(history_rebuilder, "get_tenant_id", lambda: None)
    monkeypatch.setattr(history_rebuilder, "resolved_tenant_name", lambda: "tenant-a")
    history_rebuilder._history_cache.set_local("tenant-a:conv-1", {"history": ["root"]})
    history_rebuilder._sub_agent_history_cache.set_local(
        "tenant-a:conv-1:sub-agent:RecordsAgent:struct:1",
        {"history": ["sub-agent"]},
    )

    await history_rebuilder.invalidate_history_caches("conv-1")

    assert await history_rebuilder._history_cache.get("tenant-a:conv-1") is None
    assert (
        await history_rebuilder._sub_agent_history_cache.get("tenant-a:conv-1:sub-agent:RecordsAgent:struct:1") is None
    )


async def test_invalidate_history_caches_without_any_tenant_identity_raises(monkeypatch):
    """Deletion has to be a guarantee, so a namespace it cannot reach is an error.

    With neither the request ContextVar nor a storage-layer identity, the
    delete itself could never have run (``get_database`` refuses the same
    resolution failure) — so this is a broken invariant, not a case to skip
    past, which would leave the deleted conversation's snapshots readable.
    """
    monkeypatch.setattr(history_rebuilder, "get_tenant_id", lambda: None)
    monkeypatch.setattr(history_rebuilder, "resolved_tenant_name", lambda: None)

    with pytest.raises(RuntimeError, match="Tenant identity is unresolvable"):
        await history_rebuilder.invalidate_history_caches("conv-1")


async def test_rebuilt_cached_summary_survives_hydration_eviction(monkeypatch):
    monkeypatch.setattr(history_rebuilder, "get_tenant_id", lambda: "tenant-a")
    monkeypatch.setattr(tool_registry, "is_evictable", lambda *_args: True)
    cached_summary = {"summary": "x" * 6000, "cache_id": "cr_summary123"}
    parts = [
        _part(1, "user", "first request"),
        _part(2, "tool_request", "", call_id="call_summary", tool_name="heavy_tool"),
        _part(
            3,
            "tool_response",
            "",
            call_id="call_summary",
            tool_name="heavy_tool",
            output_data={"full": "payload"},
            extra_metadata={CACHED_TOOL_RESULT_KEY: cached_summary},
            status="completed",
        ),
        _part(4, "agent_text", "done", call_id="root_1"),
        _part(5, "user", "next request"),
        _part(6, "user", "third request"),
        _part(7, "user", "fourth request"),
    ]

    with patch(
        "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_conversation_parts",
        new=AsyncMock(return_value=parts),
    ):
        history = await history_rebuilder.rebuild("conv-summary")

    tool_message = next(message for message in history if message.get("role") == MessageRole.TOOL)
    assert tool_message[CACHED_TOOL_RESULT_KEY] == cached_summary
    original_content = tool_message["content"]

    replay_tool_result_evictions(history, evicted_through_seq=7)

    assert tool_message["content"] == original_content


async def test_rebuild_does_not_skip_seq_zero_after_empty_cache_snapshot(monkeypatch):
    monkeypatch.setattr(history_rebuilder, "get_tenant_id", lambda: "tenant-a")
    history_rebuilder._history_cache.set_local(
        "tenant-a:conv-1",
        {
            "schema_version": history_rebuilder._HISTORY_CACHE_SCHEMA_VERSION,
            "history": [],
            "structural_version": 1,
            "max_seq": 0,
        },
    )

    get_parts = AsyncMock(return_value=[_part(0, "user", "first turn")])
    with patch(
        "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_conversation_parts",
        new=get_parts,
    ):
        history = await history_rebuilder.rebuild("conv-1")

    assert [message["content"] for message in history] == ["first turn"]
    assert get_parts.await_args.kwargs["min_seq"] is None


async def test_rebuild_hit_returns_cached_without_full_rebuild(monkeypatch):
    monkeypatch.setattr(
        history_rebuilder,
        "get_tenant_id",
        lambda: "tenant-a",
    )

    parts = [_part(1, "user", "hello"), _part(2, "agent_text", "hi", call_id="a1")]

    # Matching structural and append cursors prove the snapshot is current, so
    # the second read does not query parts again.
    get_parts = AsyncMock(return_value=parts)
    with patch(
        "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_conversation_parts",
        new=get_parts,
    ):
        await history_rebuilder.rebuild("conv-1")
        history = await history_rebuilder.rebuild("conv-1")

    assert len(history) == 2
    get_parts.assert_awaited_once()
    assert get_parts.await_args.kwargs.get("min_seq") is None


async def test_rebuild_invalidates_same_seq_cache_when_structural_version_changes(monkeypatch):
    monkeypatch.setattr(history_rebuilder, "get_tenant_id", lambda: "tenant-a")

    stale = [_part(1, "agent_text", "stale", call_id="a1")]
    fresh = [_part(1, "agent_text", "fresh", call_id="a1")]

    get_parts = AsyncMock(side_effect=[stale, fresh])
    # One structural_version read per rebuild: the first caches at v1, the second
    # reads v2 and the read-time comparison invalidates the stale snapshot —
    # there is no separate write-time drift read.
    get_conversation = AsyncMock(
        side_effect=[
            _conversation_versions(structural_version=1, append_seq=1),
            _conversation_versions(structural_version=2, append_seq=1),
        ]
    )
    with (
        patch(
            "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_conversation_parts", new=get_parts
        ),
        patch(
            "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_history_cursor",
            new=get_conversation,
        ),
    ):
        first = await history_rebuilder.rebuild("conv-1")
        second = await history_rebuilder.rebuild("conv-1")

    assert first[0]["content"] == "stale"
    assert second[0]["content"] == "fresh"
    assert [call.kwargs.get("min_seq") for call in get_parts.await_args_list] == [None, None]


async def test_none_structural_version_forces_full_requery_and_skips_stale_snapshot(monkeypatch):
    """A None structural_version (DB error swallowed in
    ``_get_conversation_structural_version`` or a missing column) must skip the
    cache entirely and full-rebuild from active rows.

    A regenerate bumps ``structural_version`` and soft-deletes rows at the same
    seq. With no version to key freshness against, the read must not serve the
    stale snapshot (which still contains the regenerated/replaced row) — it
    must fall through to a full active-rows re-query.
    """
    monkeypatch.setattr(history_rebuilder, "get_tenant_id", lambda: "tenant-a")

    stale = [_part(1, "agent_text", "stale", call_id="a1")]
    # Active-rows re-query after the regenerate: the replaced row is gone and
    # the regenerated turn is the only active row at the same seq.
    fresh = [_part(1, "agent_text", "regenerated", call_id="a1")]

    async def _get_parts(  # noqa: ARG001
        conversation_id, *, limit=None, min_seq=None, omit_summarized_tool_output=False, hydrate_trace_payloads=True
    ):
        # Every read takes the full (min_seq=None) active-rows query.
        if min_seq is None:
            return fresh if get_conversation.await_count >= 2 else stale
        raise AssertionError(f"unexpected scoped query with min_seq={min_seq}")

    # First read: concrete version primes the cache. Second read: None (the
    # swallowed-DB-error / missing-column case).
    get_conversation = AsyncMock(
        side_effect=[
            _conversation_versions(structural_version=1, append_seq=1),
            None,
        ]
    )

    with (
        patch(
            "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_conversation_parts",
            new=_get_parts,
        ),
        patch(
            "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_history_cursor",
            new=get_conversation,
        ),
    ):
        first = await history_rebuilder.rebuild("conv-1")
        second = await history_rebuilder.rebuild("conv-1")

    assert first[0]["content"] == "stale"
    # The stale snapshot must NOT be served — a full re-query returns the
    # active (regenerated) row.
    assert second[0]["content"] == "regenerated"
    # The None-version read must not write an unversioned cache entry that would
    # poison the next reader.
    cached = await history_rebuilder._history_cache.get("tenant-a:conv-1")
    assert isinstance(cached, dict)
    assert cached.get("structural_version") == 1


async def test_sub_agent_scoped_history_hits_shared_cache(monkeypatch):
    monkeypatch.setattr(history_rebuilder, "get_tenant_id", lambda: "tenant-a")

    parts = [
        _sub_agent_part(1, "user", "delegated question"),
        _sub_agent_part(2, "agent_text", "delegated answer", call_id="sub_call_1"),
    ]
    get_history = AsyncMock(return_value=parts)
    get_conversation = AsyncMock(return_value=_conversation_versions(structural_version=1, append_seq=2))

    with (
        patch(
            "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_sub_agent_history",
            new=get_history,
        ),
        patch(
            "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_history_cursor",
            new=get_conversation,
        ),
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
    get_history.assert_awaited_once()
    assert get_history.await_args.kwargs.get("min_seq") is None


@pytest.mark.parametrize(
    ("stale_schema_version", "stale_snapshot_extra", "what_it_predates"),
    [
        (3, {}, "the replay sidecar"),
        (
            4,
            # A complete entry: every cursor the reader needs to serve it
            # straight from cache is present, so only the schema version can
            # reject it.
            {"append_seq": 2, "before_seq": 42},
            "the cached-summary sidecar on scoped tool messages",
        ),
    ],
    ids=["pre_sidecar", "pre_cached_summary"],
)
async def test_a_stale_schema_sub_agent_snapshot_is_discarded_not_served(
    monkeypatch,
    stale_schema_version: int,
    stale_snapshot_extra: dict,
    what_it_predates: str,
):
    """A snapshot written before the current replay semantics must not be served.

    Each older schema version is missing something the current rebuild renders
    -- serving one would replay a shape the request no longer produces, which is
    both wrong output and a permanent prefix break for that conversation. The
    only thing that may reject it is the schema version, so these snapshots are
    otherwise complete.
    """
    monkeypatch.setattr(history_rebuilder, "get_tenant_id", lambda: "tenant-a")
    cache_key = "tenant-a:conv-1:sub-agent:RecordsAgent:struct:1"
    await history_rebuilder._sub_agent_history_cache.set(
        cache_key,
        {
            "schema_version": stale_schema_version,
            "structural_version": 1,
            "history": [{"role": "assistant", "content": "stale", SEQ_KEY: 2}],
            "max_seq": 2,
            **stale_snapshot_extra,
        },
    )
    parts = [
        _sub_agent_part(1, "user", "delegated question"),
        _sub_agent_part(2, "agent_text", "fresh answer", call_id="sub_call_1"),
    ]
    get_history = AsyncMock(return_value=parts)
    get_conversation = AsyncMock(return_value=_conversation_versions(structural_version=1, append_seq=2))

    with (
        patch(
            "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_sub_agent_history",
            new=get_history,
        ),
        patch(
            "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_history_cursor",
            new=get_conversation,
        ),
    ):
        result = await history_rebuilder.get_sub_agent_scoped_history_cached(
            "conv-1",
            "RecordsAgent",
            before_seq=42,
        )

    get_history.assert_awaited_once()
    assert [message["content"] for message in result] == ["delegated question", "fresh answer"], what_it_predates
    assert get_history.await_args.kwargs["min_seq"] is None
    cached = await history_rebuilder._sub_agent_history_cache.get(cache_key)
    assert cached["schema_version"] == history_rebuilder._SUB_AGENT_HISTORY_CACHE_SCHEMA_VERSION


async def test_sub_agent_scoped_history_cache_key_includes_before_seq_boundary(monkeypatch):
    monkeypatch.setattr(history_rebuilder, "get_tenant_id", lambda: "tenant-a")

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
    later_parts = second_parts[2:]
    get_history = AsyncMock(side_effect=[first_parts, later_parts])
    get_conversation = AsyncMock(return_value=_conversation_versions(structural_version=11, append_seq=44))

    with (
        patch(
            "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_sub_agent_history",
            new=get_history,
        ),
        patch(
            "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_history_cursor",
            new=get_conversation,
        ),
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
    assert [call.kwargs.get("min_seq") for call in get_history.await_args_list] == [None, 2]


async def test_sub_agent_cache_rebuilds_when_tool_response_arrives_after_request(monkeypatch):
    monkeypatch.setattr(history_rebuilder, "get_tenant_id", lambda: "tenant-a")

    request_parts = [
        _sub_agent_part(1, "user", "look it up"),
        _part(
            2,
            "tool_request",
            "",
            call_id="tool_call_1",
            parent_call_id="sub_call_1",
            tool_name="search",
            input_data={"q": "latest"},
            status="running",
        ),
    ]
    response = _part(
        3,
        "tool_response",
        "",
        call_id="tool_call_1",
        parent_call_id="sub_call_1",
        tool_name="search",
        output_data={"result": "fresh"},
        status="completed",
    )
    requested_min_seqs: list[int | None] = []

    async def _get_history(*, min_seq=None, **_kwargs):
        requested_min_seqs.append(min_seq)
        if len(requested_min_seqs) == 1:
            return request_parts
        return [response] if min_seq is not None else [*request_parts, response]

    get_conversation = AsyncMock(
        side_effect=[
            _conversation_versions(structural_version=1, append_seq=2),
            _conversation_versions(structural_version=1, append_seq=3),
        ]
    )

    with (
        patch(
            "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_sub_agent_history",
            new=_get_history,
        ),
        patch(
            "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_history_cursor",
            new=get_conversation,
        ),
    ):
        first = await history_rebuilder.get_sub_agent_scoped_history_cached("conv-1", "RecordsAgent", before_seq=42)
        second = await history_rebuilder.get_sub_agent_scoped_history_cached("conv-1", "RecordsAgent", before_seq=42)

    assert "interrupted" in next(message for message in first if message.get("role") == "tool")["content"]
    assert json.loads(next(message for message in second if message.get("role") == "tool")["content"]) == {
        "result": "fresh"
    }
    assert requested_min_seqs == [None, 2, None]


async def test_sub_agent_scoped_history_filters_cached_future_boundary(monkeypatch):
    monkeypatch.setattr(history_rebuilder, "get_tenant_id", lambda: "tenant-a")

    all_parts = [
        _sub_agent_part(1, "user", "first delegated question"),
        _sub_agent_part(2, "agent_text", "first answer", call_id="sub_call_1"),
        _sub_agent_part(43, "user", "later delegated question", parent_call_id="sub_call_2"),
        _sub_agent_part(44, "agent_text", "later answer", call_id="sub_call_2", parent_call_id="sub_call_2"),
    ]
    get_history = AsyncMock(return_value=all_parts)
    get_conversation = AsyncMock(return_value=_conversation_versions(structural_version=1, append_seq=44))

    with (
        patch(
            "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_sub_agent_history",
            new=get_history,
        ),
        patch(
            "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_history_cursor",
            new=get_conversation,
        ),
    ):
        later = await history_rebuilder.get_sub_agent_scoped_history_cached(
            "conv-1",
            "RecordsAgent",
            before_seq=84,
        )
        earlier = await history_rebuilder.get_sub_agent_scoped_history_cached(
            "conv-1",
            "RecordsAgent",
            before_seq=42,
        )

    assert [message_seq(m) for m in later] == [1, 2, 43, 44]
    assert [message_seq(m) for m in earlier] == [1, 2]
    get_history.assert_awaited_once()
    assert get_history.await_args.kwargs["before_seq"] == 84
    assert get_history.await_args.kwargs.get("min_seq") is None


async def test_sub_agent_scoped_history_rebuild_runs_off_event_loop(monkeypatch):
    monkeypatch.setattr(history_rebuilder, "get_tenant_id", lambda: "tenant-a")

    parts = [
        _sub_agent_part(1, "user", "delegated question"),
        _sub_agent_part(2, "agent_text", "delegated answer", call_id="sub_call_1"),
    ]
    get_history = AsyncMock(return_value=parts)
    get_conversation = AsyncMock(return_value=_conversation_versions(structural_version=1, append_seq=2))
    real_to_thread = history_rebuilder.asyncio.to_thread
    to_thread_targets: list[str] = []

    async def _recording_to_thread(func, /, *args, **kwargs):
        to_thread_targets.append(getattr(func, "__name__", repr(func)))
        return await real_to_thread(func, *args, **kwargs)

    with (
        patch(
            "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_sub_agent_history",
            new=get_history,
        ),
        patch(
            "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_history_cursor",
            new=get_conversation,
        ),
        patch("agentflow_core.conversations.history_rebuilder.asyncio.to_thread", _recording_to_thread),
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


async def test_sub_agent_scoped_history_invalidates_on_structural_version_change(monkeypatch):
    monkeypatch.setattr(history_rebuilder, "get_tenant_id", lambda: "tenant-a")

    stale_parts = [
        _sub_agent_part(1, "user", "delegated question"),
        _sub_agent_part(2, "agent_text", "stale answer", call_id="sub_call_1"),
    ]
    fresh_parts = [
        _sub_agent_part(1, "user", "delegated question"),
        _sub_agent_part(2, "agent_text", "fresh answer", call_id="sub_call_1"),
    ]
    get_history = AsyncMock(side_effect=[stale_parts, fresh_parts])
    # One structural_version read per call: the first caches at v1, the second
    # reads v2 and the read-time comparison invalidates the stale snapshot —
    # there is no separate write-time drift read.
    get_conversation = AsyncMock(
        side_effect=[
            _conversation_versions(structural_version=1, append_seq=2),
            _conversation_versions(structural_version=2, append_seq=2),
        ]
    )

    with (
        patch(
            "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_sub_agent_history",
            new=get_history,
        ),
        patch(
            "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_history_cursor",
            new=get_conversation,
        ),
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


async def test_rebuild_falls_through_when_new_parts_exist(monkeypatch):
    """New parts keep ``structural_version`` stable, so the next read extends
    the cached snapshot with a bounded ``seq > cached_max_seq`` query.
    """
    monkeypatch.setattr(
        history_rebuilder,
        "get_tenant_id",
        lambda: "tenant-a",
    )

    initial = [_part(1, "user", "hello"), _part(2, "agent_text", "hi", call_id="a1")]
    new_parts = [_part(3, "user", "follow-up")]

    get_parts = AsyncMock(side_effect=[initial, new_parts])
    get_conversation = AsyncMock(
        side_effect=[
            _conversation_versions(structural_version=1, append_seq=2),
            _conversation_versions(structural_version=1, append_seq=3),
        ]
    )
    with (
        patch(
            "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_conversation_parts", new=get_parts
        ),
        patch(
            "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_history_cursor",
            new=get_conversation,
        ),
    ):
        first = await history_rebuilder.rebuild("conv-1")
        assert len(first) == 2
        second = await history_rebuilder.rebuild("conv-1")

    assert len(second) == 3
    assert [call.kwargs.get("min_seq") for call in get_parts.await_args_list] == [None, 2]


async def test_rebuild_full_replays_late_tool_response_instead_of_cached_placeholder(monkeypatch):
    """A response append cannot be rebuilt from the delta alone.

    The request row is already inside the cached prefix, so feeding only the
    late response to ``_HistoryRebuilder`` would classify it as orphaned and
    leave the cached ``running`` placeholder in place. The response append
    must force one full request/response pairing pass.
    """
    monkeypatch.setattr(history_rebuilder, "get_tenant_id", lambda: "tenant-a")

    request_parts = [
        _part(1, "user", "do it"),
        _part(2, "agent_text", "", call_id="ac1"),
        _part(
            3,
            "tool_request",
            "",
            call_id="tc1",
            parent_call_id="ac1",
            root_call_id="ac1",
            tool_name="do_thing",
            input_data={"arg": 1},
            status="running",
        ),
    ]
    response = _part(
        4,
        "tool_response",
        "",
        call_id="tc1",
        parent_call_id="ac1",
        root_call_id="ac1",
        tool_name="do_thing",
        output_data={"result": "done"},
        status="completed",
    )
    all_parts = [*request_parts, response]
    min_seqs: list[int | None] = []

    async def _get_parts(
        conversation_id: str,
        *,
        limit: int | None = None,
        min_seq: int | None = None,
        omit_summarized_tool_output: bool = False,
        hydrate_trace_payloads: bool = True,
    ):  # noqa: ARG001
        min_seqs.append(min_seq)
        if len(min_seqs) == 1:
            return request_parts
        return all_parts if min_seq is None else [response]

    get_conversation = AsyncMock(
        side_effect=[
            _conversation_versions(structural_version=1, append_seq=3),
            _conversation_versions(structural_version=1, append_seq=4),
        ]
    )
    with (
        patch(
            "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_conversation_parts",
            new=_get_parts,
        ),
        patch(
            "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_history_cursor",
            new=get_conversation,
        ),
    ):
        first = await history_rebuilder.rebuild("conv-tool")
        second = await history_rebuilder.rebuild("conv-tool")

    first_tool = next(message for message in first if message.get("role") == MessageRole.TOOL)
    second_tool = next(message for message in second if message.get("role") == MessageRole.TOOL)
    assert "running" in first_tool["content"]
    assert "done" in second_tool["content"]
    assert "running" not in second_tool["content"]
    assert min_seqs == [None, 3, None]


async def test_rebuild_full_replays_out_of_order_append_below_cached_max_seq(monkeypatch):
    """A late low-seq append cannot hide behind a normal high-seq delta."""
    monkeypatch.setattr(history_rebuilder, "get_tenant_id", lambda: "tenant-a")

    initial = [_part(1, "user", "first"), _part(4, "user", "fourth")]
    all_parts = [
        _part(1, "user", "first"),
        _part(3, "user", "late third"),
        _part(4, "user", "fourth"),
        _part(5, "user", "fifth"),
    ]
    min_seqs: list[int | None] = []

    async def _get_parts(
        conversation_id: str,
        *,
        limit: int | None = None,
        min_seq: int | None = None,
        omit_summarized_tool_output: bool = False,
        hydrate_trace_payloads: bool = True,
    ):  # noqa: ARG001
        min_seqs.append(min_seq)
        if len(min_seqs) == 1:
            return initial
        return all_parts if min_seq is None else [all_parts[-1]]

    get_conversation = AsyncMock(
        side_effect=[
            _conversation_versions(structural_version=1, append_seq=2),
            _conversation_versions(structural_version=1, append_seq=4),
        ]
    )
    with (
        patch(
            "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_conversation_parts",
            new=_get_parts,
        ),
        patch(
            "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_history_cursor",
            new=get_conversation,
        ),
    ):
        await history_rebuilder.rebuild("conv-out-of-order")
        second = await history_rebuilder.rebuild("conv-out-of-order")

    assert [message["content"] for message in second] == ["first", "late third", "fourth", "fifth"]
    assert min_seqs == [None, 4, None]


async def test_rebuild_without_tenant_skips_root_history_cache(monkeypatch):
    monkeypatch.setattr(history_rebuilder, "get_tenant_id", lambda: None)
    parts = [_part(1, "user", "unscoped message")]
    get_parts = AsyncMock(side_effect=[parts, parts])

    with patch(
        "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_conversation_parts",
        new=get_parts,
    ):
        first = await history_rebuilder.rebuild("conv-1")
        second = await history_rebuilder.rebuild("conv-1")

    assert first == second
    assert get_parts.await_count == 2
    assert [call.kwargs.get("min_seq") for call in get_parts.await_args_list] == [None, None]
    assert await history_rebuilder._history_cache.get(":conv-1") is None


async def test_sub_agent_history_without_tenant_skips_cache(monkeypatch):
    monkeypatch.setattr(history_rebuilder, "get_tenant_id", lambda: None)
    parts = [
        _sub_agent_part(1, "user", "delegated question"),
        _sub_agent_part(2, "agent_text", "delegated answer", call_id="sub_call_1"),
    ]
    get_history = AsyncMock(side_effect=[parts, parts])

    with patch(
        "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_sub_agent_history",
        new=get_history,
    ):
        first = await history_rebuilder.get_sub_agent_scoped_history_cached("conv-1", "RecordsAgent", before_seq=42)
        second = await history_rebuilder.get_sub_agent_scoped_history_cached("conv-1", "RecordsAgent", before_seq=42)

    assert first == second
    assert get_history.await_count == 2
    assert [call.kwargs.get("min_seq") for call in get_history.await_args_list] == [None, None]


def _compare_variant_parts() -> tuple[SimpleNamespace, SimpleNamespace, SimpleNamespace, SimpleNamespace]:
    """One user turn answered by three compare variants.

    Variant 0 keeps the turn's ``root_call_id``; the rest are suffixed. Each
    variant reserves its own 65536-wide seq block, so siblings sit far apart on
    the seq axis even though they answer the same turn.
    """
    user_turn = _part(1, "user", "compare these", root_call_id="agent_397500f5")
    variant_0 = _part(2, "agent_text", "variant 0 answer", call_id="agent_397500f5", root_call_id="agent_397500f5")
    variant_1 = _part(
        65538,
        "agent_text",
        "variant 1 answer",
        call_id="agent_397500f5__v1",
        root_call_id="agent_397500f5__v1",
    )
    variant_2 = _part(
        131074,
        "agent_text",
        "variant 2 answer",
        call_id="agent_397500f5__v2",
        root_call_id="agent_397500f5__v2",
    )
    return user_turn, variant_0, variant_1, variant_2


async def test_delta_window_of_later_compare_variants_keeps_one_answer(monkeypatch):
    """A snapshot taken between variants must not grow a second answer.

    Variant 0 finished fast and was cached; variants 1 and 2 landed afterwards
    in their own far-away seq blocks. The delta window sees only those two, so
    resolving compare groups inside it keeps variant 1 and appends it after the
    cached variant 0 — two consecutive assistant messages for one user turn,
    exactly what ``drop_superseded_compare_variants`` exists to prevent.
    """
    monkeypatch.setattr(history_rebuilder, "get_tenant_id", lambda: "tenant-a")

    user_turn, variant_0, variant_1, variant_2 = _compare_variant_parts()
    get_parts = AsyncMock(
        side_effect=[
            [user_turn, variant_0],
            [variant_1, variant_2],
            [user_turn, variant_0, variant_1, variant_2],
        ]
    )
    get_conversation = AsyncMock(
        side_effect=[
            _conversation_versions(structural_version=1, append_seq=2),
            _conversation_versions(structural_version=1, append_seq=4),
        ]
    )
    with (
        patch(
            "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_conversation_parts", new=get_parts
        ),
        patch(
            "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_history_cursor",
            new=get_conversation,
        ),
    ):
        first = await history_rebuilder.rebuild("conv-compare")
        second = await history_rebuilder.rebuild("conv-compare")

    assert [message["content"] for message in first if message["role"] == MessageRole.ASSISTANT] == ["variant 0 answer"]
    assert [message["content"] for message in second if message["role"] == MessageRole.ASSISTANT] == [
        "variant 0 answer"
    ]
    # The split group forces the delta read to be re-taken over all active rows.
    assert [call.kwargs.get("min_seq") for call in get_parts.await_args_list] == [None, 2, None]


async def test_delta_window_holding_a_whole_compare_group_stays_on_the_delta_path(monkeypatch):
    """A window that holds every variant resolves the group by itself.

    The compare-group guard must not turn ordinary compare turns into full
    rebuilds — only the interleaving where the winner is already cached.
    """
    monkeypatch.setattr(history_rebuilder, "get_tenant_id", lambda: "tenant-a")

    user_turn, variant_0, variant_1, variant_2 = _compare_variant_parts()
    get_parts = AsyncMock(side_effect=[[user_turn], [variant_0, variant_1, variant_2]])
    get_conversation = AsyncMock(
        side_effect=[
            _conversation_versions(structural_version=1, append_seq=1),
            _conversation_versions(structural_version=1, append_seq=4),
        ]
    )
    with (
        patch(
            "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_conversation_parts", new=get_parts
        ),
        patch(
            "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_history_cursor",
            new=get_conversation,
        ),
    ):
        await history_rebuilder.rebuild("conv-compare")
        history = await history_rebuilder.rebuild("conv-compare")

    assert [message["content"] for message in history if message["role"] == MessageRole.ASSISTANT] == [
        "variant 0 answer"
    ]
    assert [call.kwargs.get("min_seq") for call in get_parts.await_args_list] == [None, 1]


async def test_cache_keys_are_tenant_scoped(monkeypatch):
    tenant = {"current": "tenant-a"}
    monkeypatch.setattr(
        history_rebuilder,
        "get_tenant_id",
        lambda: tenant["current"],
    )

    parts_a = [_part(1, "user", "tenant-a message")]
    parts_b = [_part(1, "user", "tenant-b message")]

    get_parts_call_count = {"n": 0}

    async def _get_parts(  # noqa: ARG001
        conversation_id, *, limit=None, min_seq=None, omit_summarized_tool_output=False, hydrate_trace_payloads=True
    ):
        get_parts_call_count["n"] += 1
        if tenant["current"] == "tenant-a":
            return parts_a
        return parts_b

    with patch(
        "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_conversation_parts",
        new=_get_parts,
    ):
        # Tenant A rebuilds for conv-1 → caches
        hist_a = await history_rebuilder.rebuild("conv-1")
        assert hist_a[0]["content"] == "tenant-a message"

        # Switch to Tenant B, same conversation_id → must NOT hit tenant A's cache
        tenant["current"] = "tenant-b"
        hist_b = await history_rebuilder.rebuild("conv-1")
    assert hist_b[0]["content"] == "tenant-b message"


async def test_background_cache_write_serializes_history_payload(monkeypatch, _isolate_history_cache):
    """The Redis payload written on a full rebuild must stay JSON-shaped and
    carry the rebuilt history + structural cursor (no raw parts)."""

    class CaptureRedis:
        def __init__(self) -> None:
            self.payload: str | None = None

        async def get(self, key):  # noqa: ANN001, ARG002
            return None

        async def set(self, key, payload, ex=None):  # noqa: ANN001, ARG002
            self.payload = payload

    redis = CaptureRedis()
    monkeypatch.setattr(shared_cache, "get_shared_redis", AsyncMock(return_value=redis))

    monkeypatch.setattr(history_rebuilder, "get_tenant_id", lambda: "tenant-a")
    parts = [_part(1, "user", "hello"), _part(2, "agent_text", "hi", call_id="a1")]

    with patch(
        "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_conversation_parts",
        new=AsyncMock(return_value=parts),
    ):
        await history_rebuilder.rebuild("conv-1")
        # The Redis write is fire-and-forget; drain it before asserting.
        await drain_background_tasks()

    assert redis.payload is not None
    payload = json.loads(redis.payload)
    assert payload["structural_version"] == 1
    assert payload["max_seq"] == 2
    assert payload["schema_version"] == history_rebuilder._HISTORY_CACHE_SCHEMA_VERSION
    assert "parts" not in payload
    assert [msg["role"] for msg in payload["history"]] == ["user", "assistant"]


async def test_root_rebuild_replays_tool_turn_without_agent_text_anchor(monkeypatch):
    monkeypatch.setattr(history_rebuilder, "get_tenant_id", lambda: "tenant-a")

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
        "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_conversation_parts",
        new=AsyncMock(return_value=parts),
    ):
        history = await history_rebuilder.rebuild("conv-1")

    assert [message.get("role") for message in history] == [MessageRole.USER, MessageRole.ASSISTANT, MessageRole.TOOL]
    assert history[1]["tool_calls"][0]["id"] == "tool_1"
    assert history[1]["tool_calls"][0]["function"]["name"] == "lookup"
    assert json.loads(history[2]["content"]) == {"answer": "ok"}


async def test_root_rebuild_empty_completed_result_serializes_value_not_no_output(monkeypatch):
    # An empty ``cached_tool_result`` falls through to ``output_data``, and an
    # empty-but-completed ``output_data={}`` is a valid result, not an absence.
    # It must serialize to ``{}`` (matching the sub-agent scope), never the
    # literal ``"No output"`` placeholder — the gate is ``is not None``.
    monkeypatch.setattr(history_rebuilder, "get_tenant_id", lambda: "tenant-a")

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
            extra_metadata={CACHED_TOOL_RESULT_KEY: {}},
            status="completed",
        ),
    ]

    with patch(
        "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_conversation_parts",
        new=AsyncMock(return_value=parts),
    ):
        history = await history_rebuilder.rebuild("conv-1")

    assert [message.get("role") for message in history] == [MessageRole.USER, MessageRole.ASSISTANT, MessageRole.TOOL]
    assert history[1]["tool_calls"][0]["id"] == "tool_1"
    assert history[2]["content"] != "No output"
    assert json.loads(history[2]["content"]) == {}


async def test_root_rebuild_empty_cached_tool_result_falls_back_to_output_data(monkeypatch):
    monkeypatch.setattr(history_rebuilder, "get_tenant_id", lambda: "tenant-a")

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
            extra_metadata={CACHED_TOOL_RESULT_KEY: {}},
            status="completed",
        ),
    ]

    with patch(
        "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_conversation_parts",
        new=AsyncMock(return_value=parts),
    ):
        history = await history_rebuilder.rebuild("conv-1")

    assert [message.get("role") for message in history] == [MessageRole.USER, MessageRole.ASSISTANT, MessageRole.TOOL]
    assert history[1]["tool_calls"][0]["id"] == "tool_1"
    arguments = history[1]["tool_calls"][0]["function"]["arguments"]
    assert "\\u" not in arguments
    assert json.loads(arguments) == {"query": "会议👍"}
    assert json.loads(history[2]["content"]) == {"answer": "ok"}


async def test_root_rebuild_large_tool_result_uses_typed_truncated_payload(monkeypatch):
    monkeypatch.setattr(history_rebuilder, "get_tenant_id", lambda: "tenant-a")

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
        budget_patch.setattr(result_serialization, "STORED_RESULT_MAX_CHARS", 1000)
        with patch(
            "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_conversation_parts",
            new=AsyncMock(return_value=parts),
        ):
            history = await history_rebuilder.rebuild("conv-1")

    decoded = json.loads(history[2]["content"])

    assert len(history[2]["content"]) <= 1000
    assert decoded["tool_result_type"] == "tool_result_truncated_preview"
    assert decoded["tool_result_schema_version"] == 2
    assert decoded["tool_result_truncated"] is True
    assert decoded["retrieval"]["cache_id"] == "tool_1"
    assert decoded["retrieval"]["source"] == "tool_response"
    [records_cut] = decoded["truncations"]
    assert records_cut["path"] == "records"
    assert records_cut["kind"] == "list"
    assert records_cut["total"] == 100
    assert len(decoded["preview"]["records"]) == records_cut["shown"]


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


async def test_pre_sidecar_root_snapshot_is_invalidated(monkeypatch):
    """A pre-sidecar root snapshot cannot bypass current replay semantics."""
    monkeypatch.setattr(history_rebuilder, "get_tenant_id", lambda: "tenant-a")

    await history_rebuilder._history_cache.set(
        "tenant-a:conv-1",
        {
            "schema_version": 6,
            "structural_version": 1,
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

    async def _get_parts(  # noqa: ARG001
        conversation_id, *, limit=None, min_seq=None, omit_summarized_tool_output=False, hydrate_trace_payloads=True
    ):
        calls.append(min_seq)
        return full_parts

    with patch(
        "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_conversation_parts",
        new=_get_parts,
    ):
        result = await history_rebuilder.rebuild("conv-1")

    assert calls == [None]
    assert len(result) == 2
    assert result[1]["role"] == MessageRole.ASSISTANT
    assert result[1]["content"] == "Four."
    cached = await history_rebuilder._history_cache.get("tenant-a:conv-1")
    assert cached["schema_version"] == history_rebuilder._HISTORY_CACHE_SCHEMA_VERSION


async def test_empty_first_rebuild_then_new_parts_full_rebuilds(monkeypatch):
    """A conversation whose first rebuild returned no parts caches nothing
    (empty history is never cached). On the next call, parts have been written,
    so the read full-rebuilds and picks them up.
    """
    monkeypatch.setattr(history_rebuilder, "get_tenant_id", lambda: "tenant-a")

    call_log: list[int | None] = []

    async def _get_parts(  # noqa: ARG001
        conversation_id, *, limit=None, min_seq=None, omit_summarized_tool_output=False, hydrate_trace_payloads=True
    ):
        call_log.append(min_seq)
        # First call: empty conversation
        if len(call_log) == 1:
            return []
        # Second call: parts have been written
        return [_part(1, "user", "first message")]

    get_conversation = AsyncMock(
        side_effect=[
            _conversation_versions(structural_version=0, append_seq=0),
            _conversation_versions(structural_version=0, append_seq=1),
        ]
    )
    with (
        patch(
            "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_conversation_parts",
            new=_get_parts,
        ),
        patch(
            "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_history_cursor",
            new=get_conversation,
        ),
    ):
        first = await history_rebuilder.rebuild("conv-1")
        assert first == []

        second = await history_rebuilder.rebuild("conv-1")
        assert len(second) == 1
        assert second[0]["content"] == "first message"

    # Both reads take the full (min_seq=None) path.
    assert call_log == [None, None]


async def test_rebuild_replays_user_cancellation_system_event_as_user_role(monkeypatch):
    """Smoke test: a ``user_cancellation`` system_event written by the cancel
    endpoint must surface in rebuilt history so the agent's next turn sees it.

    History rebuilder routes ``SYSTEM_EVENT_PART_TYPES`` through the user-role
    replay path (see ``agentflow_core/conversations/history_rebuilder.py:486``). The
    cancellation event content is wrapped in the canonical
    ``<system_events><user_cancellation>`` envelope so
    ``system_context.is_system_event_message`` distinguishes it from a
    real user turn during pruning/summarization.
    """
    monkeypatch.setattr(history_rebuilder, "get_tenant_id", lambda: "tenant-a")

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
        "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_conversation_parts",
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


async def test_rebuild_filters_hidden_compaction_context_marker(monkeypatch):
    monkeypatch.setattr(history_rebuilder, "get_tenant_id", lambda: "tenant-a")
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
        _part(
            8,
            "system_event",
            system_event_block("chat_configuration_changed", "Model changed"),
            extra_metadata={
                "show_in_timeline": True,
                "show_in_history": False,
                "trigger_type": "chat_configuration_changed",
            },
        ),
    ]

    with patch(
        "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_conversation_parts",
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
            "event": "history.compaction.unknown_block",
            "data": {
                "part_id": "p7",
                "part_type": "system_event",
                "inner_block_name": "history_compacted_v2",
            },
        }
    ]
    assert "search_past_conversations" not in rendered
    assert "<history_compacted>" not in rendered
    assert "<chat_configuration_changed>" not in rendered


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
        "structural_version": 2,
        "max_seq": 2,
    }

    serialized = json.dumps(snapshot, default=str)
    roundtripped = json.loads(serialized)

    assert roundtripped["history"][0]["role"] == "user"
    assert roundtripped["history"][1]["role"] == "assistant"
    assert roundtripped["structural_version"] == 2


async def test_pre_stamp_root_snapshot_is_invalidated(monkeypatch):
    """A v7 root snapshot predates the ``<sent_at/>`` anchor on user turns.

    Serving it would mix unstamped rows into a stamped rebuild, so the model
    would see a history whose newest anchor is not the current time -- and the
    prefix would change again the moment the snapshot expired.

    A complete entry: ``structural_version``, ``append_seq`` and ``max_seq`` all
    match what the reader expects, so it would be served straight from cache and
    only the schema version can reject it.
    """
    monkeypatch.setattr(history_rebuilder, "get_tenant_id", lambda: "tenant-a")

    await history_rebuilder._history_cache.set(
        "tenant-a:conv-1",
        {
            "schema_version": 7,
            "structural_version": 1,
            "append_seq": 2,
            "history": [
                {"role": "user", "content": "What is 2+2?"},
                {"role": "assistant", "content": "Four."},
            ],
            "max_seq": 2,
        },
    )

    full_parts = [
        ConversationPartData(
            id="u1",
            conversation_id="conv-1",
            part_type="user",
            seq=1,
            content="What is 2+2?",
            started_at=datetime(2026, 4, 20, 9, 0, 0),
        ),
        ConversationPartData(
            id="a1",
            conversation_id="conv-1",
            part_type="agent_text",
            seq=2,
            content="Four.",
            call_id="a1",
        ),
    ]
    calls: list[int | None] = []

    async def _get_parts(  # noqa: ARG001
        conversation_id, *, limit=None, min_seq=None, omit_summarized_tool_output=False, hydrate_trace_payloads=True
    ):
        calls.append(min_seq)
        return full_parts

    with patch(
        "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_conversation_parts",
        new=_get_parts,
    ):
        result = await history_rebuilder.rebuild("conv-1")

    # Full re-query, not a bounded delta on top of the stale snapshot.
    assert calls == [None]
    assert result[0]["content"] == (
        '<turn_context>\n<sent_at utc="2026-04-20T09:00:00+00:00"/>\n</turn_context>\n\nWhat is 2+2?'
    )
    cached = await history_rebuilder._history_cache.get("tenant-a:conv-1")
    assert cached["schema_version"] == history_rebuilder._HISTORY_CACHE_SCHEMA_VERSION


async def test_pre_stamp_sub_agent_snapshot_is_invalidated(monkeypatch):
    """A v5 scoped snapshot predates the anchor on delegated user turns.

    A complete entry: every cursor the reader needs to serve it straight from
    cache is present, so only the schema version can reject it.
    """
    monkeypatch.setattr(history_rebuilder, "get_tenant_id", lambda: "tenant-a")
    cache_key = "tenant-a:conv-1:sub-agent:RecordsAgent:struct:1"
    await history_rebuilder._sub_agent_history_cache.set(
        cache_key,
        {
            "schema_version": 5,
            "structural_version": 1,
            "append_seq": 2,
            "before_seq": 42,
            "history": [{"role": "user", "content": "delegated question", SEQ_KEY: 1}],
            "max_seq": 2,
        },
    )
    user_part = _sub_agent_part(1, "user", "delegated question")
    user_part.started_at = datetime(2026, 4, 20, 9, 0, 0)
    parts = [user_part, _sub_agent_part(2, "agent_text", "fresh answer", call_id="sub_call_1")]
    get_history = AsyncMock(return_value=parts)
    get_conversation = AsyncMock(return_value=_conversation_versions(structural_version=1, append_seq=2))

    with (
        patch(
            "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_sub_agent_history",
            new=get_history,
        ),
        patch(
            "agentflow_core.conversations.history_reads.ConversationHistoryReader.get_history_cursor",
            new=get_conversation,
        ),
    ):
        result = await history_rebuilder.get_sub_agent_scoped_history_cached(
            "conv-1",
            "RecordsAgent",
            before_seq=42,
        )

    get_history.assert_awaited_once()
    assert get_history.await_args.kwargs["min_seq"] is None
    assert result[0]["content"] == (
        '<turn_context>\n<sent_at utc="2026-04-20T09:00:00+00:00"/>\n</turn_context>\n\ndelegated question'
    )
    cached = await history_rebuilder._sub_agent_history_cache.get(cache_key)
    assert cached["schema_version"] == history_rebuilder._SUB_AGENT_HISTORY_CACHE_SCHEMA_VERSION
