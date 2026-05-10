from unittest.mock import AsyncMock

import pytest

from framework.agents._models import ChatTurnResult
from framework.agents.agent import Agent
from framework.models.executable import Event, EventMetadata, EventType, ExecutionContext
from tests.utils.mock_services import MockLLMService

pytestmark = pytest.mark.unit


def test_live_stream_metadata_marks_live_output_without_mutating_base():
    base = EventMetadata(display_name="MainAgent", additional_data={"existing": True})

    metadata = base.with_live_output("artifact_progress")

    assert metadata.content_type == "artifact_progress"
    assert metadata.display_name == "MainAgent"
    assert metadata.additional_data == {"existing": True, "live_output": True}
    assert base.additional_data == {"existing": True}


@pytest.mark.asyncio
async def test_process_chat_turn_coalesces_small_visible_delta_checkpoints(monkeypatch):
    agent = Agent(name="DurableAgent")
    context = ExecutionContext(
        call_id="call_1",
        root_call_id="call_1",
        conversation_id="conv_1",
        message_id="message_1",
    )

    async def fake_chat(**_kwargs):
        yield Event.delta(call_id="call_1", content="hel", root_call_id="call_1", seq=3)
        yield Event.delta(call_id="call_1", content="lo", root_call_id="call_1", seq=4)

    begin = AsyncMock()
    checkpoint = AsyncMock()
    monkeypatch.setattr(agent, "chat", fake_chat)
    monkeypatch.setattr("framework.agents.agent.ExecutionService.begin_assistant_message_state", begin)
    monkeypatch.setattr("framework.agents.agent.ExecutionService.checkpoint_assistant_message_state", checkpoint)

    events = []
    result = None
    async for event, maybe_result in agent._process_chat_turn(context):
        if event is not None:
            events.append(event)
        if maybe_result is not None:
            result = maybe_result

    assert [event.content for event in events] == ["hel", "lo"]
    assert result is not None
    assert result.content == "hello"
    begin.assert_awaited_once()
    durable_part_id = begin.await_args.kwargs["part_id"]
    assert durable_part_id.startswith("seg_")
    assert result.durable_text_part_id == durable_part_id
    assert begin.await_args.kwargs["content"] == "hel"
    # Mid-stream coalescing skipped the per-delta checkpoints (5 chars "hello"
    # is well under DURABLE_TEXT_CHECKPOINT_MIN_CHARS), but on clean
    # completion `_process_chat_turn` now issues a single force-checkpoint so
    # the trailing buffered text lands durably before the next stage can be
    # cancelled. The recorded content should reflect the full final buffer.
    checkpoint.assert_awaited_once()
    assert checkpoint.await_args.kwargs["part_id"] == durable_part_id
    assert checkpoint.await_args.kwargs["content"] == "hello"
    assert checkpoint.await_args.kwargs["stream_state"] == "streaming"
    assert context.assistant_message_state_part_id == durable_part_id
    assert context.assistant_message_state == "streaming"


@pytest.mark.asyncio
async def test_process_chat_turn_forwards_live_artifact_progress_delta(monkeypatch):
    agent = Agent(name="DurableAgent")
    context = ExecutionContext(
        call_id="call_1",
        root_call_id="call_1",
        conversation_id="conv_1",
        message_id="message_1",
    )
    progress_payload = {
        "type": "artifact_progress",
        "artifact_id": "art_1",
        "artifact_type": "magazine",
        "phase": "cover",
        "status": "Designing cover",
    }

    async def fake_chat(**_kwargs):
        yield Event.delta(
            call_id="call_1",
            content=progress_payload,
            root_call_id="call_1",
            metadata=EventMetadata(content_type="artifact_progress", additional_data={"live_output": True}),
            seq=3,
        )
        yield Event.delta(call_id="call_1", content="done", root_call_id="call_1", seq=4)

    begin = AsyncMock()
    checkpoint = AsyncMock()
    monkeypatch.setattr(agent, "chat", fake_chat)
    monkeypatch.setattr("framework.agents.agent.ExecutionService.begin_assistant_message_state", begin)
    monkeypatch.setattr("framework.agents.agent.ExecutionService.checkpoint_assistant_message_state", checkpoint)

    events = []
    result = None
    async for event, maybe_result in agent._process_chat_turn(context):
        if event is not None:
            events.append(event)
        if maybe_result is not None:
            result = maybe_result

    assert [event.content for event in events] == [progress_payload, "done"]
    assert events[0].metadata.content_type == "artifact_progress"
    assert events[0].metadata.additional_data["live_output"] is True
    assert result is not None
    assert result.content == "done"


def test_processed_content_events_keeps_artifact_markers_in_visible_text():
    agent = Agent(name="ArtifactAgent")
    context = ExecutionContext(call_id="call_1", root_call_id="call_1", conversation_id="conv_1")

    marker = (
        '<artifact-marker type="draft_email" id="art_123" stream_status="in_progress" has_renderable_payload="true" />'
    )

    events, visible, markers = agent._processed_content_events(
        context,
        f"Before {marker} after",
    )

    assert visible == f"Before {marker} after"
    assert markers == [marker]
    assert [event.type for event in events] == [
        EventType.DELTA,
        EventType.DELTA,
        EventType.DELTA,
    ]
    assert events[1].content == marker


@pytest.mark.asyncio
async def test_nested_chat_final_payload_preserves_artifact_marker_for_parent(monkeypatch):
    marker = (
        '<artifact-marker type="draft_email" id="art_123" stream_status="complete" has_renderable_payload="true" />'
    )

    class _PassthroughArtifactMiddleware:
        """Passthrough that re-coalesces ``<artifact-marker .../>`` across chunks.

        ``MockLLMService`` streams content split on whitespace, which fragments
        the marker's attribute list. The real ``ArtifactMiddleware`` already
        buffers tags to emit them atomically; this stub mirrors only that part
        so the consumer regex sees a complete marker.
        """

        def __init__(self, *_args, **_kwargs):
            self._buffer = ""

        async def process_chunk(self, content: str) -> str:
            self._buffer += content
            if "<artifact-marker" in self._buffer and "/>" not in self._buffer:
                # Buffered partial marker; wait for the closing `/>`.
                return ""
            output = self._buffer
            self._buffer = ""
            return output

        async def flush(self) -> str:
            output = self._buffer
            self._buffer = ""
            return output

        def drain_live_stream_payloads(self) -> list[dict]:
            return []

    agent = Agent(
        name="ArtifactAgent",
        llm_service=MockLLMService(responses=[f"Before {marker} after"]),
    )
    context = ExecutionContext(
        call_id="sub_1",
        parent_call_id="parent_1",
        root_call_id="root_1",
        conversation_id="conv_1",
    )
    monkeypatch.setattr("framework.agents.agent.ArtifactMiddleware", _PassthroughArtifactMiddleware)

    events = [event async for event in agent.chat(messages=[{"role": "user", "content": "draft"}], context=context)]

    visible_text = "".join(
        event.content for event in events if event.type == EventType.DELTA and isinstance(event.content, str)
    )
    final_payload = next(
        event.content
        for event in reversed(events)
        if event.type == EventType.DELTA and isinstance(event.content, dict) and "tool_calls" in event.content
    )

    assert visible_text == f"Before {marker} after"
    assert final_payload["final_response"] == f"Before {marker} after"
    assert final_payload["artifact_markers"] == [marker]
    assert marker in visible_text


@pytest.mark.asyncio
async def test_process_chat_turn_marks_failed_partial_on_stream_error(monkeypatch):
    agent = Agent(name="DurableAgent")
    context = ExecutionContext(
        call_id="call_1",
        root_call_id="call_1",
        conversation_id="conv_1",
        message_id="message_1",
    )

    async def fake_chat(**_kwargs):
        yield Event.delta(call_id="call_1", content="partial", root_call_id="call_1", seq=2)
        raise TimeoutError("provider stalled")

    begin = AsyncMock()
    checkpoint = AsyncMock()
    monkeypatch.setattr(agent, "chat", fake_chat)
    monkeypatch.setattr("framework.agents.agent.ExecutionService.begin_assistant_message_state", begin)
    monkeypatch.setattr("framework.agents.agent.ExecutionService.checkpoint_assistant_message_state", checkpoint)

    with pytest.raises(TimeoutError):
        async for _event, _result in agent._process_chat_turn(context):
            pass

    begin.assert_awaited_once()
    assert checkpoint.await_args.kwargs["stream_state"] == "failed_partial"
    assert checkpoint.await_args.kwargs["content"] == "partial"
    assert checkpoint.await_args.kwargs["error_info"] == {
        "error_message": "provider stalled",
        "error_type": "TimeoutError",
    }


@pytest.mark.asyncio
async def test_process_chat_turn_error_event_checkpoint_not_overwritten_by_wrapper(monkeypatch):
    """An ``EventType.ERROR`` is checkpointed with the provider's accurate
    error_message/error_type, then re-raised as ``RuntimeError`` to abort the
    turn. The outer ``except Exception`` must NOT checkpoint a second time
    with the wrapper's stringified RuntimeError — that would overwrite the
    accurate provider info recorded by the ERROR-event branch.
    """
    agent = Agent(name="DurableAgent")
    context = ExecutionContext(
        call_id="call_1",
        root_call_id="call_1",
        conversation_id="conv_1",
        message_id="message_1",
    )

    async def fake_chat(**_kwargs):
        yield Event.delta(call_id="call_1", content="visible", root_call_id="call_1", seq=2)
        yield Event.error(
            call_id="call_1",
            error_message="rate limit hit",
            error_type="RateLimitError",
            root_call_id="call_1",
            seq=3,
        )

    begin = AsyncMock()
    checkpoint = AsyncMock()
    monkeypatch.setattr(agent, "chat", fake_chat)
    monkeypatch.setattr("framework.agents.agent.ExecutionService.begin_assistant_message_state", begin)
    monkeypatch.setattr("framework.agents.agent.ExecutionService.checkpoint_assistant_message_state", checkpoint)

    with pytest.raises(RuntimeError, match="RateLimitError: rate limit hit"):
        async for _event, _result in agent._process_chat_turn(context):
            pass

    failed_calls = [call for call in checkpoint.await_args_list if call.kwargs.get("stream_state") == "failed_partial"]
    assert len(failed_calls) == 1, (
        "failed_partial must be checkpointed exactly once — the outer except "
        "Exception clobbered the ERROR-event branch's accurate error info"
    )
    assert failed_calls[0].kwargs["error_info"] == {
        "error_message": "rate limit hit",
        "error_type": "RateLimitError",
    }


@pytest.mark.asyncio
async def test_process_chat_turn_does_not_create_empty_partial_for_error_before_text(monkeypatch):
    agent = Agent(name="DurableAgent")
    context = ExecutionContext(
        call_id="call_1",
        root_call_id="call_1",
        conversation_id="conv_1",
        message_id="message_1",
    )

    async def fake_chat(**_kwargs):
        raise TimeoutError("provider stalled")
        yield  # pragma: no cover

    begin = AsyncMock()
    checkpoint = AsyncMock()
    monkeypatch.setattr(agent, "chat", fake_chat)
    monkeypatch.setattr("framework.agents.agent.ExecutionService.begin_assistant_message_state", begin)
    monkeypatch.setattr("framework.agents.agent.ExecutionService.checkpoint_assistant_message_state", checkpoint)

    with pytest.raises(TimeoutError):
        async for _event, _result in agent._process_chat_turn(context):
            pass

    begin.assert_not_awaited()
    checkpoint.assert_not_awaited()
    assert context.assistant_message_state_part_id is None


@pytest.mark.asyncio
async def test_process_chat_turn_uses_unique_durable_part_per_turn(monkeypatch):
    agent = Agent(name="DurableAgent")
    context = ExecutionContext(
        call_id="call_1",
        root_call_id="call_1",
        conversation_id="conv_1",
        message_id="message_1",
    )

    async def fake_chat(**_kwargs):
        yield Event.delta(call_id="call_1", content="text", root_call_id="call_1", seq=3)

    begin = AsyncMock()
    checkpoint = AsyncMock()
    monkeypatch.setattr(agent, "chat", fake_chat)
    monkeypatch.setattr("framework.agents.agent.ExecutionService.begin_assistant_message_state", begin)
    monkeypatch.setattr("framework.agents.agent.ExecutionService.checkpoint_assistant_message_state", checkpoint)

    results = []
    for _ in range(2):
        async for _event, maybe_result in agent._process_chat_turn(context):
            if maybe_result is not None:
                results.append(maybe_result)

    part_ids = [call.kwargs["part_id"] for call in begin.await_args_list]
    assert len(part_ids) == 2
    assert part_ids[0] != part_ids[1]
    assert [result.durable_text_part_id for result in results] == part_ids


@pytest.mark.asyncio
async def test_complete_or_record_turn_text_falls_back_when_durable_row_missing(monkeypatch):
    agent = Agent(name="DurableAgent")
    context = ExecutionContext(call_id="call_1", root_call_id="call_1", conversation_id="conv_1")
    turn_result = ChatTurnResult(
        content="visible text",
        tool_calls=[],
        reasoning="",
        content_start_seq=7,
        reasoning_start_seq=None,
        durable_text_part_id="seg_missing",
    )
    checkpoint = AsyncMock(return_value=None)
    record_text = AsyncMock()
    monkeypatch.setattr("framework.agents.agent.ExecutionService.checkpoint_assistant_message_state", checkpoint)
    monkeypatch.setattr("framework.agents.agent.ExecutionService.record_agent_text_segment", record_text)

    await agent._complete_or_record_turn_text(
        context=context,
        parent_call_id=None,
        turn_result=turn_result,
        phase="final",
    )

    checkpoint.assert_awaited_once_with(
        part_id="seg_missing",
        content="visible text",
        stream_state="completed",
        extra_metadata=None,
        completed_at=None,
    )
    record_text.assert_awaited_once()
    assert record_text.await_args.kwargs["content"] == "visible text"
    assert record_text.await_args.kwargs["seq"] == 7


@pytest.mark.asyncio
async def test_complete_or_record_turn_text_marks_failed_partial_on_checkpoint_error(monkeypatch):
    """When the completion checkpoint raises but the durable row exists,
    we MUST NOT fall through to ``_record_agent_text_segment_safe`` — that would
    leave the original row stuck in ``streaming`` state AND create a
    second row with identical content (timeline reconstruction would see
    both). Instead, mark the durable row ``failed_partial`` so timeline
    rendering has a coherent terminal state, and skip the fallback write.
    """
    agent = Agent(name="DurableAgent")
    context = ExecutionContext(call_id="call_1", root_call_id="call_1", conversation_id="conv_1")
    turn_result = ChatTurnResult(
        content="visible text",
        tool_calls=[],
        reasoning="",
        content_start_seq=7,
        reasoning_start_seq=None,
        durable_text_part_id="seg_existing",
    )

    completed_error = RuntimeError("DB lock timeout on completion checkpoint")
    checkpoint = AsyncMock(side_effect=[completed_error, None])
    record_text = AsyncMock()
    monkeypatch.setattr("framework.agents.agent.ExecutionService.checkpoint_assistant_message_state", checkpoint)
    monkeypatch.setattr("framework.agents.agent.ExecutionService.record_agent_text_segment", record_text)

    await agent._complete_or_record_turn_text(
        context=context,
        parent_call_id=None,
        turn_result=turn_result,
        phase="final",
    )

    assert checkpoint.await_count == 2
    first_call, second_call = checkpoint.await_args_list
    assert first_call.kwargs["stream_state"] == "completed"
    assert second_call.kwargs["stream_state"] == "failed_partial"
    assert second_call.kwargs["error_info"] == {
        "error_message": "DB lock timeout on completion checkpoint",
        "error_type": "RuntimeError",
    }
    record_text.assert_not_awaited()  # no duplicate segment written
    assert context.assistant_message_state == "failed_partial"
    assert context.assistant_message_state_part_id == "seg_existing"


@pytest.mark.asyncio
async def test_complete_or_record_turn_text_skips_duplicate_when_failed_partial_also_errors(monkeypatch):
    """If even the failed_partial fallback checkpoint raises, the durable
    row stays in ``streaming`` state (operator-visible inconsistency,
    logged via ``_record_context_error``) — but we still must not write
    a duplicate segment via ``record_agent_text_segment``.
    """
    agent = Agent(name="DurableAgent")
    context = ExecutionContext(call_id="call_1", root_call_id="call_1", conversation_id="conv_1")
    turn_result = ChatTurnResult(
        content="visible text",
        tool_calls=[],
        reasoning="",
        content_start_seq=7,
        reasoning_start_seq=None,
        durable_text_part_id="seg_existing",
    )

    checkpoint = AsyncMock(
        side_effect=[
            RuntimeError("completion failed"),
            RuntimeError("failed_partial also failed"),
        ]
    )
    record_text = AsyncMock()
    monkeypatch.setattr("framework.agents.agent.ExecutionService.checkpoint_assistant_message_state", checkpoint)
    monkeypatch.setattr("framework.agents.agent.ExecutionService.record_agent_text_segment", record_text)

    await agent._complete_or_record_turn_text(
        context=context,
        parent_call_id=None,
        turn_result=turn_result,
        phase="final",
    )

    assert checkpoint.await_count == 2
    record_text.assert_not_awaited()
    assert context.assistant_message_state_part_id == "seg_existing"
    # State remains None because both checkpoints failed; row is stuck streaming.
    assert context.assistant_message_state != "completed"


@pytest.mark.asyncio
async def test_prepare_run_closes_llmobs_span_when_run_state_build_raises(monkeypatch):
    """``_prepare_run`` opens an LLMObs span and then constructs
    ``_RunState``. The success path threads the span through
    ``run_state.llmobs_handle`` so ``_do``'s ``try/finally`` closes it
    once. If ``_RunState`` raises between span-open and return, ``_do``'s
    try-block never starts and the span would leak — ``_prepare_run``'s
    ``except Exception: handle.close()`` guard must close it exactly once.
    """
    agent = Agent(name="DurableAgent")
    context = ExecutionContext(
        call_id="call_1",
        root_call_id="call_1",
    )

    closed = {"count": 0}

    class _RecordingHandle:
        span = object()

        def close(self, exc_info=None):  # noqa: ARG002 — match real signature
            closed["count"] += 1

    monkeypatch.setattr(
        "framework.agents.agent.start_llmobs_span",
        lambda *args, **kwargs: _RecordingHandle(),  # noqa: ARG005 — patched signature
    )

    # Force ``_RunState(...)`` to raise — simulates any failure between
    # the span open and the return (TurnState init, dataclass field
    # default raising, etc.).
    def _raising_run_state(*args, **kwargs):  # noqa: ARG001
        raise RuntimeError("simulated _RunState build failure")

    monkeypatch.setattr("framework.agents.agent._RunState", _raising_run_state)

    with pytest.raises(RuntimeError, match="simulated _RunState build failure"):
        async for _event in agent._do(input="hi", context=context):
            pass

    assert closed["count"] == 1, (
        "LLMObs span leaked: _prepare_run's try/except should close it exactly once when _RunState construction raises."
    )


@pytest.mark.asyncio
async def test_streamed_reasoning_falls_back_when_dict_event_lacks_summary(monkeypatch):
    """Bug-bot regression: when ``content_type='reasoning'`` deltas stream but
    the closing dict event omits ``reasoning_summary``, the streamed text used
    to be silently lost. The reasoning_buffer fallback now preserves it."""
    agent = Agent(name="ReasoningAgent")
    context = ExecutionContext(
        call_id="call_1",
        root_call_id="call_1",
        conversation_id="conv_1",
        message_id="message_1",
    )

    reasoning_meta = EventMetadata(content_type="reasoning")

    async def fake_chat(**_kwargs):
        # Two reasoning chunks — text-typed events with content_type=="reasoning".
        yield Event.delta(call_id="call_1", content="Think", root_call_id="call_1", seq=1, metadata=reasoning_meta)
        yield Event.delta(call_id="call_1", content="ing.", root_call_id="call_1", seq=2, metadata=reasoning_meta)
        # Visible text follows so the turn isn't reasoning-only.
        yield Event.delta(call_id="call_1", content="Answer.", root_call_id="call_1", seq=3)
        # Closing dict event with NO ``reasoning_summary`` key — the case
        # bug-bot flagged. Without the buffer fallback, ``turn_reasoning`` would
        # be reset to "" here, losing "Thinking.".
        yield Event.delta(
            call_id="call_1",
            content={"tool_calls": [], "final_response": "Answer."},
            root_call_id="call_1",
            seq=4,
        )

    monkeypatch.setattr(agent, "chat", fake_chat)
    monkeypatch.setattr("framework.agents.agent.ExecutionService.begin_assistant_message_state", AsyncMock())
    monkeypatch.setattr("framework.agents.agent.ExecutionService.checkpoint_assistant_message_state", AsyncMock())

    result: ChatTurnResult | None = None
    async for _event, maybe_result in agent._process_chat_turn(context):
        if maybe_result is not None:
            result = maybe_result

    assert result is not None
    assert result.reasoning == "Thinking."
    assert result.content == "Answer."


@pytest.mark.asyncio
async def test_streamed_reasoning_overridden_by_dict_event_summary(monkeypatch):
    """When the dict event DOES carry ``reasoning_summary``, that wins over
    the streamed buffer — the server-side aggregation is more authoritative."""
    agent = Agent(name="ReasoningAgent")
    context = ExecutionContext(
        call_id="call_1",
        root_call_id="call_1",
        conversation_id="conv_1",
        message_id="message_1",
    )

    reasoning_meta = EventMetadata(content_type="reasoning")

    async def fake_chat(**_kwargs):
        yield Event.delta(call_id="call_1", content="raw chunk", root_call_id="call_1", seq=1, metadata=reasoning_meta)
        yield Event.delta(call_id="call_1", content="Answer.", root_call_id="call_1", seq=2)
        yield Event.delta(
            call_id="call_1",
            content={
                "tool_calls": [],
                "final_response": "Answer.",
                "reasoning_summary": "Polished summary.",
            },
            root_call_id="call_1",
            seq=3,
        )

    monkeypatch.setattr(agent, "chat", fake_chat)
    monkeypatch.setattr("framework.agents.agent.ExecutionService.begin_assistant_message_state", AsyncMock())
    monkeypatch.setattr("framework.agents.agent.ExecutionService.checkpoint_assistant_message_state", AsyncMock())

    result: ChatTurnResult | None = None
    async for _event, maybe_result in agent._process_chat_turn(context):
        if maybe_result is not None:
            result = maybe_result

    assert result is not None
    assert result.reasoning == "Polished summary."
