"""Unit tests for the debug-capture gate on ``record_llm_request_snapshot``.

Detailed request snapshots are opt-in: the recorder captures only when the
request-scoped ``request_debug_capture`` flag is set (by the chat/direct-run
handlers for ``debug=true`` or Agent Lab turns). Off-turn/background calls run
without it and must capture nothing.
"""

from __future__ import annotations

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


async def _record() -> bool:
    return await snapshot_service.record_llm_request_snapshot(
        tenant_id="tenant_a",
        context=SimpleNamespace(call_id="call_1"),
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
