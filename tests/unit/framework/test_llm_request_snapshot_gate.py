"""Unit tests for the debug-capture gate on ``record_llm_request_snapshot``.

Detailed request snapshots are opt-in: the recorder captures only when the
request-scoped ``request_debug_capture`` flag is set (by the chat/direct-run
handlers for ``debug=true`` or Agent Lab turns). Off-turn/background calls run
without it and must capture nothing.
"""

from __future__ import annotations

import asyncio
import contextlib
from types import SimpleNamespace

import pytest

from framework.observability.request_debug import request_debug_capture
from framework.services import llm_request_snapshot_service as snapshot_service


@pytest.fixture
def _recording_enqueue(monkeypatch):
    calls: list[tuple[str, dict]] = []

    async def _fake_enqueue(handler, payload):
        calls.append((handler, payload))

    @contextlib.asynccontextmanager
    async def _fake_tenant_context(_tenant_id):
        yield

    monkeypatch.setattr(snapshot_service, "enqueue_outbox", _fake_enqueue)
    monkeypatch.setattr(snapshot_service, "tenant_context", _fake_tenant_context)
    return calls


_MESSAGES = [
    {"role": "system", "content": "you are a helper"},
    {"role": "user", "content": "hi"},
]


async def _record(*, context: SimpleNamespace | None = None) -> bool:
    return await snapshot_service.record_llm_request_snapshot(
        tenant_id="tenant_a",
        context=context or SimpleNamespace(call_id="call_1"),
        usage_event_key="uek_1",
        messages=_MESSAGES,
        tools=None,
        params={"model": "m"},
    )


@pytest.mark.asyncio
async def test_snapshot_not_captured_without_debug_flag(_recording_enqueue):
    # Default contextvar is False -> recorder no-ops before any enqueue.
    assert request_debug_capture.get() is False
    assert await _record() is False
    assert _recording_enqueue == []


@pytest.mark.asyncio
async def test_snapshot_captured_when_debug_flag_set(_recording_enqueue):
    token = request_debug_capture.set(True)
    try:
        assert await _record() is True
    finally:
        request_debug_capture.reset(token)
    assert len(_recording_enqueue) == 1
    handler, payload = _recording_enqueue[0]
    assert payload["usage_event_key"] == "uek_1"
    assert payload["call_id"] == "call_1"


@pytest.mark.asyncio
async def test_scoped_sub_agent_capture_is_skipped_until_scope_is_persisted(_recording_enqueue):
    token = request_debug_capture.set(True)
    try:
        context = SimpleNamespace(call_id="call_child", parent_call_id="call_parent", conversation_id="conv_1")
        assert await _record(context=context) is False
    finally:
        request_debug_capture.reset(token)

    assert _recording_enqueue == []


@pytest.mark.asyncio
async def test_capture_rebuild_timeout_returns_unknown(monkeypatch):
    async def _slow_rebuild(_conversation_id):
        await asyncio.sleep(0.01)
        return []

    import framework.agents.history_rebuilder as history_rebuilder

    monkeypatch.setattr(history_rebuilder, "rebuild", _slow_rebuild)
    monkeypatch.setattr(snapshot_service, "_CAPTURE_REBUILD_TIMEOUT_S", 0.001)

    assert (
        await snapshot_service._rebuild_matched_at_capture(
            conversation_id="conv_1", system_prefix=[], messages_hash=b"not-a-match"
        )
        is None
    )


@pytest.mark.parametrize(
    ("matched_at_capture", "matches_now", "expected"),
    [
        (None, True, "unknown"),
        (None, False, "unknown"),
        (True, False, "conversation_advanced"),
        (False, True, "mismatch_at_capture"),
    ],
)
def test_snapshot_fidelity_does_not_turn_unknown_into_conversation_advanced(matched_at_capture, matches_now, expected):
    assert (
        snapshot_service._snapshot_fidelity(
            matched_at_capture=matched_at_capture,
            matches_now=matches_now,
        )
        == expected
    )
