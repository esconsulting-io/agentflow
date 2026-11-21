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
async def test_snapshot_captures_params_whose_json_schema_types_are_lists(_recording_enqueue):
    schema = {"type": "object", "properties": {"note": {"type": ["string", "null"]}}}
    params = {"model": "m", "response_format": {"type": "json_schema", "json_schema": {"schema": schema}}}

    assert await _record(params=params) is True
    assert len(_recording_enqueue) == 1
    recorded = _recording_enqueue[0][1]["params"]["response_format"]["json_schema"]["schema"]
    assert recorded["properties"]["note"]["type"] == ["string", "null"]


@pytest.mark.asyncio
async def test_snapshot_enqueue_defers_the_apply_off_the_request_path(monkeypatch):
    """The snapshot write must not block the provider dispatch.

    Applying the outbox row costs roughly half a dozen blocking round trips
    (claim, blob upserts, snapshot INSERT, delete, commit) and nothing on this
    request path reads the row back. The committed row is the durability
    contract — exactly the one the sibling usage event accepts — so capture
    goes through ``enqueue_outbox``, which commits and then schedules the apply
    as a fire-and-forget task, never ``enqueue_outbox_and_apply``.
    """
    applied: list[str] = []

    async def _unexpected_apply(handler, _payload):
        applied.append(handler)

    @contextlib.asynccontextmanager
    async def _fake_tenant_context(_tenant_id):
        yield

    enqueued: list[tuple[str, dict]] = []

    async def _fake_enqueue(handler, payload):
        enqueued.append((handler, payload))

    monkeypatch.setattr(snapshot_service, "enqueue_outbox", _fake_enqueue)
    monkeypatch.setattr(snapshot_service, "enqueue_outbox_and_apply", _unexpected_apply, raising=False)
    monkeypatch.setattr(snapshot_service, "tenant_context", _fake_tenant_context)

    assert await _record() is True
    assert [handler for handler, _ in enqueued] == ["record_llm_request_snapshot"]
    assert applied == []


@pytest.mark.asyncio
async def test_scoped_sub_agent_capture_records_explicit_history_scope(_recording_enqueue):
    context = SimpleNamespace(call_id="call_child", parent_call_id="call_parent", conversation_id="conv_1")
    assert await _record(context=context) is True

    assert len(_recording_enqueue) == 1
    payload = _recording_enqueue[0][1]
    assert payload["history_scope"] == "delegated"
    assert "history_reconstruction" not in payload["params"]
    assert payload["capture_reason"] == "delegated"


@pytest.mark.asyncio
async def test_responses_continuation_does_not_claim_root_history_fidelity(_recording_enqueue, monkeypatch):
    async def _unexpected_rebuild(**_kwargs):
        raise AssertionError("provider-managed continuation must not compare a delta to rebuilt history")

    monkeypatch.setattr(snapshot_service, "_rebuild_capture_reason", _unexpected_rebuild)

    assert await _record(
        context=SimpleNamespace(call_id="call_responses_continuation", conversation_id="conv_1"),
        params={
            "api": "responses",
            "uses_previous_response_id": True,
            "provider_request": {"previous_response_id": "resp_1", "input": [{"role": "user"}]},
        },
    )

    payload = _recording_enqueue[0][1]
    assert payload["capture_reason"] == "continuation"
    assert payload["params"]["provider_request"]["previous_response_id"] == "resp_1"


@pytest.mark.asyncio
async def test_turn_local_system_message_does_not_claim_root_history_fidelity(_recording_enqueue, monkeypatch):
    async def _unexpected_rebuild(**_kwargs):
        raise AssertionError("turn-local system messages are not present in rebuilt history")

    monkeypatch.setattr(snapshot_service, "_rebuild_capture_reason", _unexpected_rebuild)

    assert await _record(
        context=SimpleNamespace(call_id="call_turn_local_context", conversation_id="conv_1"),
        messages=[
            {"role": "system", "content": "Stable prompt."},
            {"role": "user", "content": "Current turn."},
            {"role": "developer", "content": "Turn-local request context."},
        ],
    )

    assert _recording_enqueue[0][1]["capture_reason"] == "mid_turn"


@pytest.mark.asyncio
async def test_checkpointed_conversation_does_not_record_a_false_mismatch(_recording_enqueue, monkeypatch):
    """A checkpointed turn sends a windowed history, so no verdict is possible.

    Preparation rebuilds from ``min_seq=covered_until_seq`` and prepends a
    synthesized summary, while the capture rebuild sees the *full* history — so
    the hashes can never agree and every checkpointed conversation used to be
    recorded as ``mismatch_at_capture``, i.e. asserted drift that never
    happened. The honest verdict is no verdict.

    Preparation states the fact in ``params["history_windowed"]`` rather than
    leaving it to be recognised from the summary envelope's text.
    """

    async def _unexpected_rebuild(**_kwargs):
        raise AssertionError("a windowed history must not be compared against a full rebuild")

    monkeypatch.setattr(snapshot_service, "_rebuild_capture_reason", _unexpected_rebuild)

    assert await _record(
        context=SimpleNamespace(call_id="call_checkpointed", conversation_id="conv_1"),
        params={"model": "m", "history_windowed": True},
        messages=[
            {"role": "system", "content": "you are a helper"},
            # Block-shaped content: the retired string sniff could not see a
            # summary here at all, so this turn recorded a false mismatch.
            {"role": "user", "content": [{"type": "text", "text": "summary of earlier turns"}]},
            {"role": "user", "content": "hi"},
        ],
    )

    reason = _recording_enqueue[0][1]["capture_reason"]
    assert reason == "checkpointed"
    assert snapshot_service._snapshot_fidelity(capture_reason=reason, matches_now=False) == "unknown"


@pytest.mark.asyncio
async def test_absent_history_windowed_flag_still_compares_a_full_turn_boundary(_recording_enqueue, monkeypatch):
    """No flag means not windowed — the boundary must still earn a verdict.

    The flag defaults to absent for every caller that does not window, so an
    over-eager default here would silently stop recording the fidelity signal
    for ordinary turns.
    """
    rebuilds: list[str] = []

    async def _rebuild(*, conversation_id, system_prefix, replay_hash):
        rebuilds.append(conversation_id)
        return "verified"

    monkeypatch.setattr(snapshot_service, "_rebuild_capture_reason", _rebuild)

    assert await _record(
        context=SimpleNamespace(call_id="call_plain_boundary", conversation_id="conv_1"),
        params={"model": "m"},
    )

    assert rebuilds == ["conv_1"]
    assert _recording_enqueue[0][1]["capture_reason"] == "verified"


@pytest.mark.asyncio
async def test_tool_loop_capture_reads_no_conversation_parts(_recording_enqueue, monkeypatch):
    """A mid-turn dispatch must not pay for a rebuild it cannot use.

    On a tool-loop iteration the dual-cursor history cache cannot serve a delta
    window, so ``rebuild`` fell back to a full ``get_conversation_parts`` scan —
    per iteration, for a rebuild that produced one boolean and was discarded.
    """
    parts_calls: list[str] = []

    from framework.services.conversation_service import ConversationService

    async def _counting_get_conversation_parts(conversation_id, *_args, **_kwargs):
        parts_calls.append(conversation_id)
        return []

    monkeypatch.setattr(
        ConversationService,
        "get_conversation_parts",
        staticmethod(_counting_get_conversation_parts),
    )

    assert await _record(
        context=SimpleNamespace(call_id="call_tool_loop", conversation_id="conv_1"),
        messages=[
            {"role": "system", "content": "you are a helper"},
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": None, "tool_calls": [{"id": "call_a", "type": "function"}]},
            {"role": "tool", "tool_call_id": "call_a", "content": "tool output"},
        ],
    )

    assert parts_calls == []
    assert _recording_enqueue[0][1]["capture_reason"] == "mid_turn"


@pytest.mark.asyncio
async def test_root_turn_boundary_still_records_the_capture_verdict(_recording_enqueue, monkeypatch):
    """The regression signal the check exists for must survive the new guard."""

    async def _matching_rebuild(_conversation_id):
        return [{"role": "user", "content": "hi"}]

    import framework.agents.history_rebuilder as history_rebuilder

    monkeypatch.setattr(history_rebuilder, "rebuild", _matching_rebuild)

    assert await _record(context=SimpleNamespace(call_id="call_root", conversation_id="conv_1"))

    assert _recording_enqueue[0][1]["capture_reason"] == "verified"


@pytest.mark.asyncio
async def test_capture_rebuild_timeout_returns_unknown(monkeypatch):
    async def _slow_rebuild(_conversation_id):
        await asyncio.sleep(0.01)
        return []

    import framework.agents.history_rebuilder as history_rebuilder

    monkeypatch.setattr(history_rebuilder, "rebuild", _slow_rebuild)
    monkeypatch.setattr(snapshot_service, "_CAPTURE_REBUILD_TIMEOUT_S", 0.001)

    assert (
        await snapshot_service._rebuild_capture_reason(
            conversation_id="conv_1", system_prefix=[], replay_hash=b"not-a-match"
        )
        == "rebuild_error"
    )


@pytest.mark.parametrize(
    ("capture_reason", "matches_now", "expected"),
    [
        (None, True, "unknown"),
        (None, False, "unknown"),
        ("delegated", True, "unknown"),
        ("continuation", True, "unknown"),
        ("checkpointed", True, "unknown"),
        ("mid_turn", True, "unknown"),
        # The actionable absence still makes no fidelity claim.
        ("rebuild_error", True, "unknown"),
        ("verified", True, "verified_at_capture"),
        ("verified", False, "conversation_advanced"),
        ("mismatch", True, "mismatch_at_capture"),
    ],
)
def test_snapshot_fidelity_does_not_turn_unknown_into_conversation_advanced(capture_reason, matches_now, expected):
    assert (
        snapshot_service._snapshot_fidelity(
            capture_reason=capture_reason,
            matches_now=matches_now,
        )
        == expected
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["system", "developer"])
async def test_prefix_only_request_still_verifies_against_empty_history(_recording_enqueue, role):
    """A prompt-prefix-only request carries no conversation content to window.

    It reconstructs against an empty history without reading anything, so the
    capture-window guard must not turn it away — these are the calls the read
    path reports as ``verified_at_capture``.
    """
    assert await _record(
        context=SimpleNamespace(call_id="call_prefix_only"),
        messages=[{"role": role, "content": "Be helpful and concise."}],
    )

    assert _recording_enqueue[0][1]["capture_reason"] == "verified"
