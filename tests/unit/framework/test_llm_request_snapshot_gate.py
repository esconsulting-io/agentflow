"""Unit tests for durable ``record_llm_request_snapshot`` capture.

Every provider call is captured, including calls without a debug flag and
delegated calls whose root-history reconstruction is intentionally unavailable.
"""

from __future__ import annotations

import asyncio
import contextlib
from types import SimpleNamespace

import pytest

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
async def test_snapshot_captured_without_debug_flag(_recording_enqueue):
    assert await _record() is True
    assert len(_recording_enqueue) == 1


@pytest.mark.asyncio
async def test_scoped_sub_agent_capture_preserves_provider_request_contract(_recording_enqueue):
    context = SimpleNamespace(call_id="call_child", parent_call_id="call_parent", conversation_id="conv_1")
    assert await _record(context=context) is True

    assert len(_recording_enqueue) == 1
    payload = _recording_enqueue[0][1]
    assert payload["params"]["history_reconstruction"] == "scoped_unavailable"
    assert payload["rebuild_hash_matched_at_capture"] is None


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
