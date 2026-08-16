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

    monkeypatch.setattr(snapshot_service, "enqueue_outbox_and_apply", _fake_enqueue)
    monkeypatch.setattr(snapshot_service, "tenant_context", _fake_tenant_context)
    return calls


_MESSAGES = [
    {"role": "system", "content": "you are a helper"},
    {"role": "user", "content": "hi"},
]


async def _record(
    *,
    context: SimpleNamespace | None = None,
    params: dict | None = None,
    messages: list[dict] | None = None,
) -> bool:
    return await snapshot_service.record_llm_request_snapshot(
        tenant_id="tenant_a",
        context=context or SimpleNamespace(call_id="call_1"),
        usage_event_key="uek_1",
        messages=messages or _MESSAGES,
        tools=None,
        params=params or {"model": "m"},
    )


@pytest.mark.asyncio
async def test_snapshot_captured_without_debug_flag(_recording_enqueue):
    assert await _record() is True
    assert len(_recording_enqueue) == 1
    assert _recording_enqueue[0][1]["history_scope"] == "conversation"


@pytest.mark.asyncio
async def test_scoped_sub_agent_capture_records_explicit_history_scope(_recording_enqueue):
    context = SimpleNamespace(call_id="call_child", parent_call_id="call_parent", conversation_id="conv_1")
    assert await _record(context=context) is True

    assert len(_recording_enqueue) == 1
    payload = _recording_enqueue[0][1]
    assert payload["history_scope"] == "delegated"
    assert "history_reconstruction" not in payload["params"]
    assert payload["rebuild_hash_matched_at_capture"] is None


@pytest.mark.asyncio
async def test_responses_continuation_does_not_claim_root_history_fidelity(_recording_enqueue, monkeypatch):
    async def _unexpected_rebuild(**_kwargs):
        raise AssertionError("provider-managed continuation must not compare a delta to rebuilt history")

    monkeypatch.setattr(snapshot_service, "_rebuild_matched_at_capture", _unexpected_rebuild)

    assert await _record(
        context=SimpleNamespace(call_id="call_responses_continuation", conversation_id="conv_1"),
        params={
            "api": "responses",
            "uses_previous_response_id": True,
            "provider_request": {"previous_response_id": "resp_1", "input": [{"role": "user"}]},
        },
    )

    payload = _recording_enqueue[0][1]
    assert payload["rebuild_hash_matched_at_capture"] is None
    assert payload["params"]["provider_request"]["previous_response_id"] == "resp_1"


@pytest.mark.asyncio
async def test_turn_local_system_message_does_not_claim_root_history_fidelity(_recording_enqueue, monkeypatch):
    async def _unexpected_rebuild(**_kwargs):
        raise AssertionError("turn-local system messages are not present in rebuilt history")

    monkeypatch.setattr(snapshot_service, "_rebuild_matched_at_capture", _unexpected_rebuild)

    assert await _record(
        context=SimpleNamespace(call_id="call_turn_local_context", conversation_id="conv_1"),
        messages=[
            {"role": "system", "content": "Stable prompt."},
            {"role": "user", "content": "Current turn."},
            {"role": "developer", "content": "Turn-local request context."},
        ],
    )

    assert _recording_enqueue[0][1]["rebuild_hash_matched_at_capture"] is None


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
