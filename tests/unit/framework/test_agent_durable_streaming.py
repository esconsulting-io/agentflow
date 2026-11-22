import asyncio
import copy
import enum
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.exc import SQLAlchemyError

from framework.agents._models import (
    ChatTurnPayload,
    ChatTurnResult,
    LLMCallOverrides,
    RuntimeContextInvariants,
    TurnOutcome,
    TurnState,
    _RunState,
)
from framework.agents.agent import (
    DURABLE_TEXT_CHECKPOINT_MIN_INTERVAL_SECONDS,
    Agent,
    _finish_reason_value,
    _segment_part_id,
)
from framework.cancellation import OperationCancelled
from framework.execution.runtime_context import AgentInvocationMode, RuntimeContext
from framework.llm.litellm_service import LiteLLMService, StreamIdleTimeout
from framework.models.executable import Event, EventMetadata, EventType, ExecutionContext
from framework.models.memory_policy import MemoryPolicy
from framework.services.artifact_service import ArtifactPresentationContractError
from framework.services.outbox_handlers import HANDLER_RECORD_AGENT_TEXT_SEGMENT
from framework.streaming.artifact_middleware import ArtifactFinalizationError, ArtifactMiddleware
from framework.streaming.event_collection import collect_events_to_json
from tests.fixtures.nonpersistent_agent import nonpersistent_agent_admission
from tests.utils.mock_services import MockLLMService

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _stub_trace_phase_persistence(monkeypatch):
    mock = AsyncMock()
    monkeypatch.setattr("framework.agents.trace_phases.ExecutionService.record_trace_phase", mock)
    return mock


def _terminal_payload(
    *,
    final_response: str = "",
    tool_calls: list | None = None,
    reasoning_summary: str | None = None,
    thinking_blocks: list | None = None,
    reasoning_items: dict | None = None,
    streamed_artifact_ids: list | None = None,
    stream_diagnostics: dict | None = None,
) -> ChatTurnPayload:
    return ChatTurnPayload(
        final_response=final_response,
        tool_calls=tool_calls or [],
        reasoning_summary=reasoning_summary,
        thinking_blocks=thinking_blocks,
        reasoning_items=reasoning_items,
        streamed_artifact_ids=streamed_artifact_ids or [],
        stream_diagnostics=stream_diagnostics,
    )


def _content_chunk(text: str, finish_reason: object | None = None):
    return SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=text), finish_reason=finish_reason)])


def _tool_call_chunk(
    *,
    call_id: str | None,
    name: str | None = None,
    arguments: str | None = None,
    index: int | None = 0,
    finish_reason: object | None = None,
    extra_tool_calls: list[SimpleNamespace] | None = None,
):
    tool_calls = [
        SimpleNamespace(
            index=index,
            id=call_id,
            function=SimpleNamespace(name=name, arguments=arguments),
        )
    ]
    if extra_tool_calls:
        tool_calls.extend(extra_tool_calls)
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                delta=SimpleNamespace(tool_calls=tool_calls),
                finish_reason=finish_reason,
            )
        ]
    )


def _tool_call_delta(
    *,
    call_id: str | None,
    name: str | None = None,
    arguments: str | None = None,
    index: int | None = 0,
) -> SimpleNamespace:
    return SimpleNamespace(
        index=index,
        id=call_id,
        function=SimpleNamespace(name=name, arguments=arguments),
    )


class _NoopResponseChain:
    def prepare_metadata(self) -> dict:
        return {}

    async def record(self, _metadata: dict) -> None:
        return None


def _run_state_for_finish_reason() -> _RunState:
    return _RunState(
        request_context=RuntimeContext(
            memory_enabled=True, agent_invocation_mode=AgentInvocationMode.DIRECT, memory_policy=MemoryPolicy()
        ),
        response_chain=_NoopResponseChain(),
        executor=SimpleNamespace(),
        params=LLMCallOverrides(model="openai/gpt-5.4"),
        system_messages=[],
        tools=[],
        injection_invariants=RuntimeContextInvariants(),
        max_turns=3,
        max_reflection_attempts=0,
        effective_reflection=False,
        original_user_content="Please answer.",
        reflection_history=[],
        turn_state=TurnState(),
        llmobs_handle=None,
        execution_start=0.0,
    )


class _FinishReasonEnum(enum.Enum):
    LENGTH = "length"


class _NumericFinishReasonEnum(enum.Enum):
    CODE = 1


@pytest.mark.parametrize("raw_finish_reason", [1, _NumericFinishReasonEnum.CODE])
def test_finish_reason_value_rejects_unexpected_types(raw_finish_reason):
    with pytest.raises(TypeError, match="finish_reason"):
        _finish_reason_value(raw_finish_reason)


def test_finish_reason_value_treats_empty_string_as_absent():
    assert _finish_reason_value("") is None


class _FinishReasonLLMService:
    def __init__(self, finish_reason: object, *, intermediate_finish_reason: object | None = None) -> None:
        self.finish_reason = finish_reason
        self.intermediate_finish_reason = intermediate_finish_reason

    async def create_response(self, **_kwargs):
        async def _stream():
            yield _content_chunk("Partial ", finish_reason=self.intermediate_finish_reason)
            yield _content_chunk("answer")
            yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(), finish_reason=self.finish_reason)])

        return _stream()


class _ToolCallDeltaOnlyLLMService:
    def __init__(self, chunks: list[SimpleNamespace] | None = None) -> None:
        self.chunks = chunks or [
            _tool_call_chunk(call_id="call_lookup", name="lookup", arguments='{"query":'),
            _tool_call_chunk(call_id="call_lookup", arguments='"status"}'),
            SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(), finish_reason="tool_calls")]),
        ]

    async def create_response(self, **_kwargs):
        async def _stream():
            for chunk in self.chunks:
                yield chunk

        return _stream()


class _ResponsesIncompleteLLMService:
    async def create_response(self, **kwargs):
        # This deliberately uses the real Responses adapter: the acceptance
        # contract is that response.incomplete maps to finish_reason="length"
        # before the agent decides whether the accepted final answer truncated.
        async def _responses_stream():
            yield SimpleNamespace(type="response.output_text.delta", output_index=0, delta="Partial ")
            yield SimpleNamespace(type="response.output_text.delta", output_index=0, delta="answer")
            yield SimpleNamespace(
                type="response.incomplete",
                response=SimpleNamespace(id="resp_incomplete", output=[]),
            )

        return LiteLLMService()._adapt_responses_stream(
            _responses_stream(),
            kwargs["response_metadata"],
            model=kwargs["model"],
        )


async def _run_finish_reason_turn(monkeypatch, llm_service, *, persist_trace_phases: bool = False):
    agent = Agent(
        name="FinishReasonAgent",
        llm_service=llm_service,
        llm_config={"model": "openai/gpt-5.4", "temperature": 0.0},
    )
    context = ExecutionContext(
        call_id="call_finish_reason",
        root_call_id="call_finish_reason",
        conversation_id="conv_finish_reason",
        message_id="message_finish_reason",
        persist_trace_phases=persist_trace_phases,
        conversation_history=[{"role": "user", "content": "Please answer."}],
    )
    captured_metadata: dict = {}

    async def _fake_complete_or_record_turn_text(**kwargs):
        captured_metadata.update(kwargs.get("extra_metadata") or {})

    monkeypatch.setattr(agent, "_record_agent_reasoning_segment_safe", AsyncMock())
    monkeypatch.setattr(agent, "_complete_or_record_turn_text", _fake_complete_or_record_turn_text)
    monkeypatch.setattr("framework.agents.agent.enqueue_outbox_and_apply", AsyncMock())
    monkeypatch.setattr(
        "framework.agents.agent.ExecutionService.checkpoint_assistant_message_state",
        AsyncMock(return_value=True),
    )

    events: list[Event] = []
    outcome: TurnOutcome | None = None
    async for event, maybe_outcome in agent._run_turn(
        context=context,
        run_state=_run_state_for_finish_reason(),
        conversation_part_ids_appended_as_continuations=set(),
    ):
        if event is not None:
            events.append(event)
        if maybe_outcome is not None:
            outcome = maybe_outcome
    return events, outcome, captured_metadata, context


@pytest.mark.asyncio
async def test_completion_phase_covers_chat_payload_handoff_before_assessment(monkeypatch):
    events, outcome, _captured_metadata, _context = await _run_finish_reason_turn(
        monkeypatch,
        _FinishReasonLLMService("stop"),
        persist_trace_phases=True,
    )

    assert outcome == TurnOutcome.COMPLETED
    phase_start = next(
        event
        for event in events
        if event.type == EventType.START
        and event.metadata
        and event.metadata.additional_data.get("phase_name") == "complete_chat_turn"
    )
    phase_end = next(
        event
        for event in events
        if event.type == EventType.END
        and event.metadata
        and event.metadata.additional_data.get("phase_name") == "complete_chat_turn"
    )
    assessment_start = next(
        event
        for event in events
        if event.type == EventType.START
        and event.metadata
        and event.metadata.additional_data.get("phase_name") == "assess_final_response"
    )

    assert phase_start.seq < phase_end.seq
    # The completion phase stays open across the payload handoff and closes as the very
    # next traced step begins, leaving no untraced gap before the assessment.
    assert assessment_start.seq == phase_end.seq + 1
    assert phase_end.timestamp <= assessment_start.timestamp


@pytest.mark.asyncio
async def test_completion_phase_handoff_does_not_record_expected_generator_exit(monkeypatch):
    """Closing ``Agent.chat`` after its payload is a normal turn handoff."""
    persisted_events: list[Event] = []
    monkeypatch.setattr(
        "framework.agents.agent.queue_trace_phase_persistence",
        lambda _context, event: persisted_events.append(event),
    )

    _events, outcome, _captured_metadata, _context = await _run_finish_reason_turn(
        monkeypatch,
        _FinishReasonLLMService("stop"),
        persist_trace_phases=True,
    )

    assert outcome == TurnOutcome.COMPLETED
    completion_ends = [
        event
        for event in persisted_events
        if event.type == EventType.END
        and event.metadata
        and event.metadata.additional_data.get("phase_name") == "complete_chat_turn"
    ]
    assert len(completion_ends) == 1
    assert completion_ends[0].content["success"] is True
    assert "error_type" not in completion_ends[0].content


def test_live_stream_metadata_marks_live_output_without_mutating_base():
    base = EventMetadata(display_name="MainAgent", additional_data={"existing": True})

    metadata = base.with_live_output("artifact_progress")

    assert metadata.content_type == "artifact_progress"
    assert metadata.display_name == "MainAgent"
    assert metadata.additional_data == {"existing": True, "live_output": True}
    assert base.additional_data == {"existing": True}


def test_preparing_tool_call_events_skip_malformed_function_names():
    agent = Agent(
        name="ToolPreparingAgent",
        llm_service=_ToolCallDeltaOnlyLLMService(),
        llm_config={"model": "openai/gpt-5.4", "temperature": 0.0},
    )
    context = ExecutionContext(call_id="call_tool_prepare_bad_name", root_call_id="call_tool_prepare_bad_name")

    events = agent._preparing_tool_call_events(
        context=context,
        tool_calls_buffer={
            "index:0": {"id": "call_bad_type", "type": "function", "function": {"name": 123, "arguments": ""}},
            "index:1": {"id": "call_blank", "type": "function", "function": {"name": " ", "arguments": ""}},
        },
        buffer_keys=["index:0", "index:1"],
        emitted_tool_call_ids=set(),
    )

    assert events == []


@pytest.mark.asyncio
async def test_sse_tool_call_deltas_emit_preparing_progress_before_stream_completes():
    agent = Agent(
        name="ToolPreparingAgent",
        llm_service=_ToolCallDeltaOnlyLLMService(),
        llm_config={"model": "openai/gpt-5.4", "temperature": 0.0},
    )
    context = ExecutionContext(
        call_id="call_tool_prepare",
        root_call_id="call_tool_prepare",
        message_id="message_tool_prepare",
        conversation_history=[{"role": "user", "content": "Look this up."}],
    )

    events: list[Event] = []
    async for event, payload in agent.chat(
        messages=context.conversation_history,
        context=context,
        response_chain=_NoopResponseChain(),
        tools=[],
    ):
        if event is not None:
            events.append(event)
        if payload is not None:
            assert payload.tool_calls == [
                {
                    "id": "call_lookup",
                    "type": "function",
                    "function": {"name": "lookup", "arguments": '{"query":"status"}'},
                }
            ]

    async def _event_stream():
        for event in events:
            yield event

    public_events = await collect_events_to_json(_event_stream(), include_trace_phases=True)
    progress_events = [
        event
        for event in public_events
        if isinstance(event.get("content"), dict)
        and event["content"].get("type") == "tool_progress"
        and event["content"].get("phase") == "preparing"
    ]
    assert len(progress_events) == 1
    assert progress_events[0]["call_id"] == "call_lookup"
    assert progress_events[0]["content"] == {
        "type": "tool_progress",
        "phase": "preparing",
        "status": "Preparing...",
    }
    assert progress_events[0]["metadata"]["content_type"] == "tool_progress"
    assert progress_events[0]["metadata"]["display_name"] == "lookup"

    preparing_index = public_events.index(progress_events[0])
    stream_end_index = next(
        index
        for index, event in enumerate(public_events)
        if event["type"] == "end"
        and event.get("metadata", {}).get("trace_phase") is True
        and event["metadata"].get("phase_name") == "stream_model_response"
    )
    assert preparing_index < stream_end_index


@pytest.mark.asyncio
async def test_agent_lab_emits_model_request_assembly_before_provider_phase():
    agent = Agent(
        name="TracePreparationAgent",
        llm_service=_ToolCallDeltaOnlyLLMService(),
        llm_config={"model": "openai/gpt-5.4", "temperature": 0.0},
    )
    context = ExecutionContext(
        call_id="call_trace_preparation",
        root_call_id="call_trace_preparation",
        conversation_id="conv_trace_preparation",
        persist_trace_phases=True,
        conversation_history=[{"role": "user", "content": "Look this up."}],
    )

    events = [
        event
        async for event, _payload in agent._process_chat_turn(
            context,
            response_chain=_NoopResponseChain(),
            tools=[],
            durable_stream=False,
        )
        if event is not None
    ]
    phase_names = [
        event.metadata.additional_data["phase_name"]
        for event in events
        if event.type == EventType.START and event.metadata and event.metadata.additional_data.get("trace_phase")
    ]
    assert phase_names == [
        "prepare_model_request",
        "prepare_model_stream",
        "stream_model_response",
        "finalize_model_response",
        "record_response_chain",
    ]
    for phase_name in phase_names:
        assert (
            sum(
                event.type == EventType.END
                and event.metadata
                and event.metadata.additional_data.get("phase_name") == phase_name
                for event in events
            )
            == 1
        )


@pytest.mark.asyncio
async def test_sse_tool_call_preparing_progress_dedupes_interleaved_delta_orders():
    chunks = [
        _tool_call_chunk(
            call_id="call_lookup",
            arguments="{",
            index=0,
            extra_tool_calls=[
                _tool_call_delta(call_id=None, name="late_tool", arguments="{", index=2),
            ],
        ),
        _tool_call_chunk(
            call_id="call_lookup",
            name="lookup",
            arguments='"query":',
            index=0,
            extra_tool_calls=[
                _tool_call_delta(call_id="call_email", name="send_email", arguments="{", index=1),
                _tool_call_delta(call_id="call_late", arguments='"value":', index=2),
            ],
        ),
        _tool_call_chunk(
            call_id="call_lookup",
            arguments='"status"}',
            index=0,
            extra_tool_calls=[
                _tool_call_delta(call_id="call_email", arguments='"body":"hello"}', index=1),
                _tool_call_delta(call_id="call_late", arguments='"done"}', index=2),
            ],
        ),
        SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(), finish_reason="tool_calls")]),
    ]
    agent = Agent(
        name="ToolPreparingAgent",
        llm_service=_ToolCallDeltaOnlyLLMService(chunks),
        llm_config={"model": "openai/gpt-5.4", "temperature": 0.0},
    )
    context = ExecutionContext(
        call_id="call_tool_prepare_interleaved",
        root_call_id="call_tool_prepare_interleaved",
        message_id="message_tool_prepare_interleaved",
        conversation_history=[{"role": "user", "content": "Use several tools."}],
    )

    events: list[Event] = []
    payload_tool_calls: list[dict] | None = None
    async for event, payload in agent.chat(
        messages=context.conversation_history,
        context=context,
        response_chain=_NoopResponseChain(),
        tools=[],
    ):
        if event is not None:
            events.append(event)
        if payload is not None:
            payload_tool_calls = payload.tool_calls

    async def _event_stream():
        for event in events:
            yield event

    public_events = await collect_events_to_json(_event_stream())
    progress_events = [
        event
        for event in public_events
        if isinstance(event.get("content"), dict)
        and event["content"].get("type") == "tool_progress"
        and event["content"].get("phase") == "preparing"
    ]
    progress_by_call_id = {event["call_id"]: event["content"] for event in progress_events}
    assert progress_by_call_id == {
        "call_lookup": {"type": "tool_progress", "phase": "preparing", "status": "Preparing..."},
        "call_late": {"type": "tool_progress", "phase": "preparing", "status": "Preparing..."},
        "call_email": {"type": "tool_progress", "phase": "preparing", "status": "Preparing..."},
    }
    payload_by_call_id = {tool_call["id"]: tool_call for tool_call in payload_tool_calls or []}
    assert payload_by_call_id == {
        "call_lookup": {
            "id": "call_lookup",
            "type": "function",
            "function": {"name": "lookup", "arguments": '{"query":"status"}'},
        },
        "call_late": {
            "id": "call_late",
            "type": "function",
            "function": {"name": "late_tool", "arguments": '{"value":"done"}'},
        },
        "call_email": {
            "id": "call_email",
            "type": "function",
            "function": {"name": "send_email", "arguments": '{"body":"hello"}'},
        },
    }


@pytest.mark.parametrize("finish_reason", ["length", _FinishReasonEnum.LENGTH])
@pytest.mark.asyncio
async def test_length_finish_reason_marks_accepted_final_response(monkeypatch, finish_reason):
    events, outcome, captured_metadata, context = await _run_finish_reason_turn(
        monkeypatch,
        _FinishReasonLLMService(finish_reason),
    )

    assert outcome == TurnOutcome.COMPLETED
    assert captured_metadata["final_response"] is True
    assert captured_metadata["truncated"] is True
    assert context.get_custom_metrics()["llm_finish_reason_counts"] == {"length": 1}
    assert context.get_custom_metrics()["last_llm_finish_reason"] == "length"
    assert context.get_custom_metrics()["final_llm_finish_reason"] == "length"
    assert context.get_custom_metrics()["final_response_truncated"] is True
    status_events = [
        event
        for event in events
        if event.type == EventType.REFINEMENT
        and isinstance(event.content, dict)
        and event.content.get("status") == "response_length_limit_reached"
    ]
    assert len(status_events) == 1
    assert status_events[0].content == {
        "status": "response_length_limit_reached",
        "terminal_outcome": "incomplete",
        "execution_status": "failed",
        "stop_reason": "max_tokens",
        "finish_reason": "length",
        "truncated": True,
        "call_id": "call_finish_reason",
        "conversation_id": "conv_finish_reason",
    }
    assert status_events[0].metadata.content_type == "json"
    assert status_events[0].metadata.show_in_timeline is False
    assert status_events[0].metadata.additional_data == status_events[0].content
    status_index = events.index(status_events[0])
    visible_delta_indexes = [
        index for index, event in enumerate(events) if event.type == EventType.DELTA and isinstance(event.content, str)
    ]
    assert visible_delta_indexes
    assert status_index > max(visible_delta_indexes)
    persist_start_index = next(
        index
        for index, event in enumerate(events)
        if event.type == EventType.START
        and isinstance(event.content, dict)
        and event.content.get("name") == "persist_final_response"
    )
    persist_end_index = next(
        index
        for index, event in enumerate(events)
        if event.type == EventType.END and event.metadata.additional_data.get("phase_name") == "persist_final_response"
    )
    assert persist_start_index < status_index < persist_end_index


@pytest.mark.asyncio
async def test_stop_finish_reason_does_not_mark_truncation(monkeypatch):
    events, outcome, captured_metadata, context = await _run_finish_reason_turn(
        monkeypatch,
        _FinishReasonLLMService("stop"),
    )

    assert outcome == TurnOutcome.COMPLETED
    assert captured_metadata["final_response"] is True
    assert "truncated" not in captured_metadata
    assert context.get_custom_metrics()["llm_finish_reason_counts"] == {"stop": 1}
    assert context.get_custom_metrics()["last_llm_finish_reason"] == "stop"
    assert context.get_custom_metrics()["final_llm_finish_reason"] == "stop"
    assert context.get_custom_metrics()["final_response_truncated"] is False
    assert not [
        event
        for event in events
        if event.type == EventType.REFINEMENT
        and isinstance(event.content, dict)
        and event.content.get("status") == "response_length_limit_reached"
    ]


@pytest.mark.asyncio
async def test_terminal_finish_reason_overrides_mid_stream_value(monkeypatch):
    events, outcome, captured_metadata, context = await _run_finish_reason_turn(
        monkeypatch,
        _FinishReasonLLMService("stop", intermediate_finish_reason="length"),
    )

    assert outcome == TurnOutcome.COMPLETED
    assert captured_metadata["final_response"] is True
    assert "truncated" not in captured_metadata
    assert context.get_custom_metrics()["llm_finish_reason_counts"] == {"stop": 1}
    assert context.get_custom_metrics()["final_llm_finish_reason"] == "stop"
    assert context.get_custom_metrics()["final_response_truncated"] is False
    assert not [
        event
        for event in events
        if event.type == EventType.REFINEMENT
        and isinstance(event.content, dict)
        and event.content.get("status") == "response_length_limit_reached"
    ]


@pytest.mark.asyncio
async def test_responses_incomplete_marks_accepted_final_response(monkeypatch):
    events, outcome, captured_metadata, context = await _run_finish_reason_turn(
        monkeypatch,
        _ResponsesIncompleteLLMService(),
    )

    assert outcome == TurnOutcome.COMPLETED
    assert captured_metadata["final_response"] is True
    assert captured_metadata["truncated"] is True
    assert context.get_custom_metrics()["llm_finish_reason_counts"] == {"length": 1}
    assert context.get_custom_metrics()["final_llm_finish_reason"] == "length"
    assert context.get_custom_metrics()["final_response_truncated"] is True
    assert [
        event
        for event in events
        if event.type == EventType.REFINEMENT
        and isinstance(event.content, dict)
        and event.content.get("status") == "response_length_limit_reached"
    ]


@pytest.mark.asyncio
async def test_process_chat_turn_coalesces_small_visible_delta_checkpoints(monkeypatch):
    agent = Agent(name="DurableAgent", llm_config={"model": "openai/gpt-5.4"})
    context = ExecutionContext(
        call_id="call_1",
        root_call_id="call_1",
        conversation_id="conv_1",
        message_id="message_1",
    )

    async def fake_chat(**_kwargs):
        yield Event.delta(call_id="call_1", content="hel", root_call_id="call_1", seq=3), None
        yield Event.delta(call_id="call_1", content="lo", root_call_id="call_1", seq=4), None
        yield None, _terminal_payload(final_response="hello")

    enqueue = AsyncMock()
    checkpoint = AsyncMock()
    monkeypatch.setattr(agent, "chat", fake_chat)
    monkeypatch.setattr("framework.agents.agent.enqueue_outbox_and_apply", enqueue)
    monkeypatch.setattr("framework.agents.agent.ExecutionService.checkpoint_assistant_message_state", checkpoint)

    events = []
    result = None
    async for event, maybe_result in agent._process_chat_turn(context):
        if event is not None:
            events.append(event)
        if maybe_result is not None:
            result = maybe_result

    visible_events = [
        event.content for event in events if event.type == EventType.DELTA and isinstance(event.content, str)
    ]
    assert visible_events == ["hel", "lo"]
    assert result is not None
    assert result.content == "hello"
    # The non-terminal streaming begin is routed through the outbox so a hard
    # kill still recovers the durable row.
    enqueue.assert_awaited_once()
    handler_name, begin_payload = enqueue.await_args.args
    assert handler_name == HANDLER_RECORD_AGENT_TEXT_SEGMENT
    durable_part_id = begin_payload["part_id"]
    assert durable_part_id.startswith("seg_")
    assert result.durable_text_part_id == durable_part_id
    assert begin_payload["content"] == "hel"
    assert begin_payload["status"] == "streaming"
    assert begin_payload["extra_metadata"]["stream_state"] == "streaming"
    assert begin_payload["extra_metadata"]["partial"] is True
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
async def test_mid_stream_checkpoints_honor_the_configured_interval(monkeypatch):
    """A slow drip of small deltas checkpoints on the interval, not per delta.

    Each mid-stream checkpoint is a full ``update_conversation_part``
    transaction that takes an exclusive ``conversations`` row lock, so the
    interval is the knob that bounds how much that serialises against the
    rest of the turn. Nine deltas 0.3s apart span 2.4s of stream time; the
    expected checkpoint times are derived from
    ``DURABLE_TEXT_CHECKPOINT_MIN_INTERVAL_SECONDS`` rather than written out,
    so this asserts the constant is *honoured* instead of re-encoding its
    current value. Each delta is one character, well under
    ``DURABLE_TEXT_CHECKPOINT_MIN_CHARS``, so only the interval can fire.
    """
    agent = Agent(name="DurableAgent", llm_config={"model": "openai/gpt-5.4"})
    context = ExecutionContext(
        call_id="call_1",
        root_call_id="call_1",
        conversation_id="conv_1",
        message_id="message_1",
    )

    clock = {"now": 0.0}
    fake_time = SimpleNamespace(
        monotonic=lambda: clock["now"],
        perf_counter=lambda: clock["now"],
    )
    monkeypatch.setattr("framework.agents.agent.time", fake_time)

    delta_count = 9
    delta_spacing = 0.3

    async def fake_chat(**_kwargs):
        for index in range(delta_count):
            clock["now"] = index * delta_spacing
            yield Event.delta(call_id="call_1", content="x", root_call_id="call_1", seq=3 + index), None
            # Let the fire-and-forget durable write settle so the next
            # checkpoint is gated by the interval, not by an in-flight task.
            await asyncio.sleep(0)
            await asyncio.sleep(0)
        yield None, _terminal_payload(final_response="x" * delta_count)

    checkpoint_clock_times: list[float] = []

    async def _checkpoint(**kwargs):
        checkpoint_clock_times.append(clock["now"])
        return None

    monkeypatch.setattr(agent, "chat", fake_chat)
    monkeypatch.setattr("framework.agents.agent.enqueue_outbox_and_apply", AsyncMock())
    monkeypatch.setattr("framework.agents.agent.ExecutionService.checkpoint_assistant_message_state", _checkpoint)

    async for _event, _maybe_result in agent._process_chat_turn(context):
        pass

    # The last entry is the forced terminal flush that lands trailing text
    # below both thresholds; everything before it is a mid-stream checkpoint.
    mid_stream_times = checkpoint_clock_times[:-1]

    expected: list[float] = []
    last_checkpoint = 0.0
    for index in range(delta_count):
        delta_time = index * delta_spacing
        if delta_time - last_checkpoint >= DURABLE_TEXT_CHECKPOINT_MIN_INTERVAL_SECONDS:
            expected.append(delta_time)
            last_checkpoint = delta_time
    assert expected, "the drip must span more than one interval or this test proves nothing"
    assert mid_stream_times == expected


@pytest.mark.asyncio
async def test_process_chat_turn_passes_refreshed_system_messages_to_chat(monkeypatch):
    agent = Agent(name="DurableAgent", llm_config={"model": "openai/gpt-5.4"})
    context = ExecutionContext(
        call_id="call_1",
        root_call_id="call_1",
        conversation_id="conv_1",
        message_id="message_1",
    )
    request_context = RuntimeContext(
        memory_enabled=True, agent_invocation_mode=AgentInvocationMode.DIRECT, memory_policy=MemoryPolicy()
    )
    original_messages = [{"role": "system", "content": "old prompt"}]
    refreshed_messages = [{"role": "system", "content": "current prompt"}]
    refresh = AsyncMock(return_value=refreshed_messages)
    captured: dict[str, object] = {}

    async def fake_chat(**kwargs):
        captured["system_messages"] = kwargs["system_messages"]
        yield None, _terminal_payload(final_response="done")

    monkeypatch.setattr(agent, "_refresh_user_memory_for_model_call", refresh)
    monkeypatch.setattr(agent, "chat", fake_chat)

    events = []
    async for event, _result in agent._process_chat_turn(
        context,
        request_context=request_context,
        system_messages=original_messages,
        durable_stream=False,
    ):
        if event is not None:
            events.append(event)

    refresh_events = [
        event
        for event in events
        if event.metadata is not None and event.metadata.additional_data.get("phase_name") == "refresh_user_memory"
    ]
    assert [event.type for event in refresh_events] == [EventType.START, EventType.END]

    assert captured["system_messages"] is refreshed_messages
    refresh.assert_awaited_once_with(
        request_context=request_context,
        system_messages=original_messages,
        response_chain=None,
    )


@pytest.mark.asyncio
async def test_process_chat_turn_yields_first_delta_before_durable_begin_finishes(monkeypatch):
    agent = Agent(name="DurableAgent", llm_config={"model": "openai/gpt-5.4"})
    context = ExecutionContext(
        call_id="call_1",
        root_call_id="call_1",
        conversation_id="conv_1",
        message_id="message_1",
    )
    begin_started = asyncio.Event()
    allow_begin_finish = asyncio.Event()
    begin_finished = False

    async def fake_chat(**_kwargs):
        yield Event.delta(call_id="call_1", content="hel", root_call_id="call_1", seq=3), None
        yield Event.delta(call_id="call_1", content="lo", root_call_id="call_1", seq=4), None
        yield None, _terminal_payload(final_response="hello")

    async def enqueue(_handler_name, _payload):
        nonlocal begin_finished
        begin_started.set()
        await allow_begin_finish.wait()
        begin_finished = True

    checkpoint = AsyncMock()
    monkeypatch.setattr(agent, "chat", fake_chat)
    monkeypatch.setattr("framework.agents.agent.enqueue_outbox_and_apply", enqueue)
    monkeypatch.setattr("framework.agents.agent.ExecutionService.checkpoint_assistant_message_state", checkpoint)

    stream = agent._process_chat_turn(context)
    try:
        first_event, first_result = await asyncio.wait_for(stream.__anext__(), timeout=0.5)

        assert first_result is None
        assert first_event is not None
        assert first_event.content == "hel"
        await asyncio.wait_for(begin_started.wait(), timeout=0.5)
        assert begin_finished is False
        checkpoint.assert_not_awaited()

        allow_begin_finish.set()
        remaining_events = []
        result = None
        async for event, maybe_result in stream:
            if event is not None:
                remaining_events.append(event)
            if maybe_result is not None:
                result = maybe_result
    finally:
        await stream.aclose()

    assert [event.content for event in remaining_events if isinstance(event.content, str)] == ["lo"]
    assert result is not None
    assert result.content == "hello"
    assert begin_finished is True
    checkpoint.assert_awaited_once()
    assert checkpoint.await_args.kwargs["content"] == "hello"


@pytest.mark.asyncio
async def test_process_chat_turn_forwards_live_artifact_progress_delta(monkeypatch):
    agent = Agent(name="DurableAgent", llm_config={"model": "openai/gpt-5.4"})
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
        yield (
            Event.delta(
                call_id="call_1",
                content=progress_payload,
                root_call_id="call_1",
                metadata=EventMetadata(content_type="artifact_progress", additional_data={"live_output": True}),
                seq=3,
            ),
            None,
        )
        yield Event.delta(call_id="call_1", content="done", root_call_id="call_1", seq=4), None
        yield None, _terminal_payload(final_response="done")

    begin = AsyncMock()
    checkpoint = AsyncMock()
    monkeypatch.setattr(agent, "chat", fake_chat)
    monkeypatch.setattr("framework.agents.agent.ExecutionService.begin_assistant_message_state", begin)
    monkeypatch.setattr("framework.agents.agent.enqueue_outbox_and_apply", AsyncMock())
    monkeypatch.setattr("framework.agents.agent.ExecutionService.checkpoint_assistant_message_state", checkpoint)

    events = []
    result = None
    async for event, maybe_result in agent._process_chat_turn(context):
        if event is not None:
            events.append(event)
        if maybe_result is not None:
            result = maybe_result

    visible_events = [
        event
        for event in events
        if event.type == EventType.DELTA
        and (
            isinstance(event.content, str)
            or (isinstance(event.content, dict) and event.content.get("type") == "artifact_progress")
        )
    ]
    assert [event.content for event in visible_events] == [progress_payload, "done"]
    assert visible_events[0].metadata.content_type == "artifact_progress"
    assert visible_events[0].metadata.additional_data["live_output"] is True
    assert result is not None
    assert result.content == "done"


@pytest.mark.asyncio
async def test_process_chat_turn_emits_reasoning_and_text_trace_phases(monkeypatch):
    agent = Agent(name="ReasoningAgent", llm_config={"model": "openai/gpt-5.4"})
    context = ExecutionContext(
        call_id="call_1",
        root_call_id="call_1",
        conversation_id="conv_1",
        message_id="message_1",
        persist_trace_phases=True,
    )

    async def fake_chat(**_kwargs):
        yield (
            Event.delta(
                call_id="call_1",
                content="thinking",
                root_call_id="call_1",
                metadata=EventMetadata(content_type="reasoning"),
                seq=2,
            ),
            None,
        )
        yield Event.delta(call_id="call_1", content="answer", root_call_id="call_1", seq=3), None
        yield None, _terminal_payload(final_response="answer", reasoning_summary="thinking")

    monkeypatch.setattr(agent, "chat", fake_chat)
    monkeypatch.setattr("framework.agents.agent.enqueue_outbox_and_apply", AsyncMock())
    monkeypatch.setattr("framework.agents.agent.ExecutionService.checkpoint_assistant_message_state", AsyncMock())

    events = []
    async for event, _maybe_result in agent._process_chat_turn(context):
        if event is not None:
            events.append(event)
    phase_starts = [
        event
        for event in events
        if event.type == EventType.START and isinstance(event.content, dict) and event.content.get("role") == "phase"
    ]
    phase_names = [event.content["name"] for event in phase_starts]

    assert phase_names == ["reasoning_output", "text_output"]
    assert phase_starts[0].metadata.additional_data["call_type"] == "phase"
    assert phase_starts[0].metadata.show_in_timeline is False


@pytest.mark.asyncio
async def test_process_chat_turn_consumes_terminal_payload_fields(monkeypatch):
    """Every terminal-payload field lands on the ChatTurnResult, and no
    dict-shaped Event ever rides the delta channel to a client-bound stream."""
    agent = Agent(name="DurableAgent", llm_config={"model": "openai/gpt-5.4"})
    context = ExecutionContext(
        call_id="call_1",
        root_call_id="call_1",
        conversation_id="conv_1",
        message_id="message_1",
    )

    tool_calls = [{"id": "call_a", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}]
    thinking_blocks = [{"type": "thinking", "thinking": "step", "signature": "sig"}]
    reasoning_items = {"items": [{"id": "ri_1"}]}
    stream_diagnostics = {"stream_model_response": {"provider_chunk_count": 1}}

    async def fake_chat(**_kwargs):
        yield Event.delta(call_id="call_1", content="Ans", root_call_id="call_1", seq=2), None
        yield (
            None,
            _terminal_payload(
                final_response="Answer.",
                tool_calls=tool_calls,
                reasoning_summary="Summary.",
                thinking_blocks=thinking_blocks,
                reasoning_items=reasoning_items,
                streamed_artifact_ids=["art_1", "art_2"],
                stream_diagnostics=stream_diagnostics,
            ),
        )

    monkeypatch.setattr(agent, "chat", fake_chat)
    monkeypatch.setattr("framework.agents.agent.ExecutionService.begin_assistant_message_state", AsyncMock())
    monkeypatch.setattr("framework.agents.agent.enqueue_outbox_and_apply", AsyncMock())
    monkeypatch.setattr("framework.agents.agent.ExecutionService.checkpoint_assistant_message_state", AsyncMock())

    events = []
    result = None
    async for event, maybe_result in agent._process_chat_turn(context):
        if event is not None:
            # The old dict-sentinel Event protocol is structurally impossible now:
            # the terminal signal travels as a payload, never as a DELTA dict.
            assert not (
                event.type == EventType.DELTA and isinstance(event.content, dict) and "final_response" in event.content
            )
            events.append(event)
        if maybe_result is not None:
            result = maybe_result

    assert result is not None
    assert result.tool_calls == tool_calls
    assert result.reasoning == "Summary."
    assert result.thinking_blocks == thinking_blocks
    assert result.reasoning_items == reasoning_items
    assert result.streamed_artifact_ids == ["art_1", "art_2"]
    assert result.stream_diagnostics == stream_diagnostics
    # Divergence repair appended the missing suffix ("Ans" streamed, "Answer." final).
    assert result.content == "Answer."
    assert "".join(e.content for e in events if isinstance(e.content, str)) == "Answer."


@pytest.mark.asyncio
async def test_text_turn_signed_reasoning_persists_exact_provenance(monkeypatch):
    """Visible text turns persist the same replay fence as tool-only turns."""
    agent = Agent(name="ReasoningPersistenceAgent", llm_config={"model": "openai/gpt-5.4"})
    context = ExecutionContext(
        call_id="call_1",
        root_call_id="call_1",
        conversation_id="conv_1",
    )
    context.active_model = "anthropic/claude-sonnet-4-6"
    blocks = [{"type": "thinking", "thinking": "answer", "signature": "sig"}]
    record_text = AsyncMock()
    monkeypatch.setattr("framework.agents.agent.ExecutionService.record_agent_text_segment", record_text)

    await agent._complete_or_record_turn_text(
        context=context,
        parent_call_id=None,
        turn_result=ChatTurnResult(
            content="answer",
            tool_calls=[],
            reasoning="",
            content_start_seq=2,
            reasoning_start_seq=None,
            thinking_blocks=blocks,
        ),
        phase="final",
    )

    assert record_text.await_args.kwargs["extra_metadata"] == {
        "thinking_blocks": blocks,
        "reasoning_provenance": {"model": "anthropic/claude-sonnet-4-6"},
    }


def _is_dict_sentinel_event(event: Event) -> bool:
    """True iff ``event`` carries the OLD terminal dict-sentinel content shape.

    The removed protocol rode the DELTA channel as an ``Event`` whose
    ``content`` was a key-sniffable dict holding both ``final_response`` and
    ``tool_calls`` (``_process_chat_turn`` selected it via
    ``isinstance(event.content, dict) and "tool_calls" in event.content``).
    Live artifact-progress deltas are also dict-content DELTAs but carry a
    ``type`` key and never these two — so this predicate isolates exactly the
    superseded sentinel, not legitimate dict deltas.
    """
    return (
        event.type == EventType.DELTA
        and isinstance(event.content, dict)
        and "final_response" in event.content
        and "tool_calls" in event.content
    )


@pytest.mark.asyncio
async def test_dict_sentinel_terminal_event_never_reaches_consumer(monkeypatch):
    """Regression guard: the old terminal dict-sentinel Event shape is
    structurally impossible to deliver to a client.

    A turn whose terminal payload carries BOTH a final_response and tool_calls
    is the exact case the removed dict-sentinel encoded. Drive the full
    consumer-facing path — ``_process_chat_turn``'s event stream and the
    ``collect_events_to_json`` collector that serializes a non-stream HTTP
    response — and assert no Event with the sentinel dict content (``dict``
    holding both ``final_response`` and ``tool_calls``) is ever yielded or
    collected. The terminal signal now travels as a ``ChatTurnPayload`` on the
    second tuple slot, never as an Event.
    """
    agent = Agent(name="DurableAgent", llm_config={"model": "openai/gpt-5.4"})
    context = ExecutionContext(
        call_id="call_1",
        root_call_id="call_1",
        conversation_id="conv_1",
        message_id="message_1",
    )

    tool_calls = [{"id": "call_a", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}]

    async def fake_chat(**_kwargs):
        yield Event.delta(call_id="call_1", content="Visible answer.", root_call_id="call_1", seq=2), None
        yield None, _terminal_payload(final_response="Visible answer.", tool_calls=tool_calls)

    monkeypatch.setattr(agent, "chat", fake_chat)
    monkeypatch.setattr("framework.agents.agent.ExecutionService.begin_assistant_message_state", AsyncMock())
    monkeypatch.setattr("framework.agents.agent.enqueue_outbox_and_apply", AsyncMock())
    monkeypatch.setattr("framework.agents.agent.ExecutionService.checkpoint_assistant_message_state", AsyncMock())

    consumer_events: list[Event] = []
    result = None
    async for event, maybe_result in agent._process_chat_turn(context):
        if event is not None:
            assert not _is_dict_sentinel_event(event), "old dict-sentinel Event reached the _process_chat_turn consumer"
            consumer_events.append(event)
        if maybe_result is not None:
            result = maybe_result

    # The terminal tool_calls arrived via the payload, not via any Event.
    assert result is not None
    assert result.tool_calls == tool_calls
    assert any(isinstance(e.content, str) and e.content for e in consumer_events)

    # The non-stream HTTP collector serializes the same Event stream; no
    # collected dict carries the sentinel shape either.
    async def _replay_consumer_events():
        for event in consumer_events:
            yield event

    collected = await collect_events_to_json(_replay_consumer_events())
    assert all(
        not ("final_response" in (item.get("content") or {}) and "tool_calls" in (item.get("content") or {}))
        for item in collected
        if isinstance(item.get("content"), dict)
    )


def test_processed_content_events_keeps_artifact_markers_in_visible_text():
    agent = Agent(name="ArtifactAgent", llm_config={"model": "openai/gpt-5.4"})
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
            self.generation_feedback = None
            self.generation_failure_explanation = None
            self.generation_repair_mode = None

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

        @property
        def streamed_artifact_ids(self) -> list[str]:
            # Passthrough persists no artifact rows.
            return []

    agent = Agent(
        name="ArtifactAgent",
        llm_service=MockLLMService(responses=[f"Before {marker} after"]),
        llm_config={"model": "openai/gpt-5.4"},
    )
    context = ExecutionContext(
        call_id="sub_1",
        parent_call_id="parent_1",
        root_call_id="root_1",
        conversation_id="conv_1",
    )
    monkeypatch.setattr("framework.agents.agent.ArtifactMiddleware", _PassthroughArtifactMiddleware)

    yielded = [pair async for pair in agent.chat(messages=[{"role": "user", "content": "draft"}], context=context)]

    events = [event for event, payload in yielded if event is not None]
    payloads = [payload for event, payload in yielded if payload is not None]

    # The terminal payload is the only non-event yield; it never rides the
    # delta channel as an Event, so no dict-shaped Event can reach a client.
    assert len(payloads) == 1
    assert all(payload is None for event, payload in yielded if event is not None)
    final_payload = payloads[0]

    visible_text = "".join(
        event.content for event in events if event.type == EventType.DELTA and isinstance(event.content, str)
    )

    assert visible_text == f"Before {marker} after"
    assert final_payload.final_response == f"Before {marker} after"
    assert marker in visible_text


@pytest.mark.asyncio
async def test_chat_propagates_artifact_presentation_contract_errors(monkeypatch):
    class _RejectingArtifactMiddleware:
        def __init__(self, *_args, **_kwargs):
            pass

        async def process_chunk(self, _content: str) -> str:
            raise ArtifactPresentationContractError("artifact is not reusable in this conversation")

    agent = Agent(
        name="ArtifactAgent",
        llm_service=MockLLMService(responses=['<artifact ref="art_foreign" />']),
        llm_config={"model": "openai/gpt-5.4"},
    )
    context = ExecutionContext(
        call_id="call_artifact_contract",
        root_call_id="call_artifact_contract",
        conversation_id="conv_artifact_contract",
    )
    monkeypatch.setattr("framework.agents.agent.ArtifactMiddleware", _RejectingArtifactMiddleware)

    emitted_text: list[str] = []
    with pytest.raises(ArtifactPresentationContractError, match="not reusable"):
        async for event, _payload in agent.chat(
            messages=[{"role": "user", "content": "show the artifact"}],
            context=context,
        ):
            if event is not None and event.type == EventType.DELTA and isinstance(event.content, str):
                emitted_text.append(event.content)

    assert '<artifact ref="art_foreign" />' not in "".join(emitted_text)


@pytest.mark.asyncio
async def test_process_chat_turn_marks_failed_partial_on_stream_error(monkeypatch):
    agent = Agent(name="DurableAgent", llm_config={"model": "openai/gpt-5.4"})
    context = ExecutionContext(
        call_id="call_1",
        root_call_id="call_1",
        conversation_id="conv_1",
        message_id="message_1",
    )

    async def fake_chat(**_kwargs):
        yield Event.delta(call_id="call_1", content="partial", root_call_id="call_1", seq=2), None
        raise TimeoutError("provider stalled")

    enqueue = AsyncMock()
    checkpoint = AsyncMock()
    monkeypatch.setattr(agent, "chat", fake_chat)
    monkeypatch.setattr("framework.agents.agent.enqueue_outbox_and_apply", enqueue)
    monkeypatch.setattr("framework.agents.agent.ExecutionService.checkpoint_assistant_message_state", checkpoint)

    with pytest.raises(TimeoutError):
        async for _event, _result in agent._process_chat_turn(context):
            pass

    enqueue.assert_awaited_once()
    assert enqueue.await_args.args[0] == HANDLER_RECORD_AGENT_TEXT_SEGMENT
    assert checkpoint.await_args.kwargs["stream_state"] == "failed_partial"
    assert checkpoint.await_args.kwargs["content"] == "partial"
    assert checkpoint.await_args.kwargs["error_info"] == {
        "error_message": "provider stalled",
        "error_type": "TimeoutError",
    }


@pytest.mark.asyncio
async def test_process_chat_turn_terminal_durable_checkpoint_errors_propagate(monkeypatch):
    agent = Agent(name="DurableAgent", llm_config={"model": "openai/gpt-5.4"})
    context = ExecutionContext(
        call_id="call_1",
        root_call_id="call_1",
        conversation_id="conv_1",
        message_id="message_1",
    )

    async def fake_chat(**_kwargs):
        yield Event.delta(call_id="call_1", content="visible", root_call_id="call_1", seq=2), None
        yield None, _terminal_payload(final_response="visible")

    terminal_error = RuntimeError("durable checkpoint failed")
    begin = AsyncMock()
    checkpoint = AsyncMock(side_effect=[terminal_error, None])
    monkeypatch.setattr(agent, "chat", fake_chat)
    monkeypatch.setattr("framework.agents.agent.ExecutionService.begin_assistant_message_state", begin)
    monkeypatch.setattr("framework.agents.agent.enqueue_outbox_and_apply", AsyncMock())
    monkeypatch.setattr("framework.agents.agent.ExecutionService.checkpoint_assistant_message_state", checkpoint)

    with pytest.raises(RuntimeError, match="durable checkpoint failed"):
        async for _event, _result in agent._process_chat_turn(context):
            pass

    assert checkpoint.await_count == 2
    first_call, second_call = checkpoint.await_args_list
    assert first_call.kwargs["stream_state"] == "streaming"
    assert second_call.kwargs["stream_state"] == "failed_partial"
    errors = context.get_custom_metrics().get("persistence_errors") or []
    assert errors[0]["op"] == "Agent.checkpoint assistant message (streaming)"
    assert errors[0]["error_message"] == "durable checkpoint failed"


@pytest.mark.asyncio
async def test_process_chat_turn_error_event_checkpoint_not_overwritten_by_wrapper(monkeypatch):
    """An ``EventType.ERROR`` is checkpointed with the provider's accurate
    error_message/error_type, then re-raised as ``RuntimeError`` to abort the
    turn. The outer ``except Exception`` must NOT checkpoint a second time
    with the wrapper's stringified RuntimeError — that would overwrite the
    accurate provider info recorded by the ERROR-event branch.
    """
    agent = Agent(name="DurableAgent", llm_config={"model": "openai/gpt-5.4"})
    context = ExecutionContext(
        call_id="call_1",
        root_call_id="call_1",
        conversation_id="conv_1",
        message_id="message_1",
    )

    async def fake_chat(**_kwargs):
        yield Event.delta(call_id="call_1", content="visible", root_call_id="call_1", seq=2), None
        yield (
            Event.error(
                call_id="call_1",
                error_message="rate limit hit",
                error_type="RateLimitError",
                root_call_id="call_1",
                seq=3,
            ),
            None,
        )

    begin = AsyncMock()
    checkpoint = AsyncMock()
    monkeypatch.setattr(agent, "chat", fake_chat)
    monkeypatch.setattr("framework.agents.agent.ExecutionService.begin_assistant_message_state", begin)
    monkeypatch.setattr("framework.agents.agent.enqueue_outbox_and_apply", AsyncMock())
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
    agent = Agent(name="DurableAgent", llm_config={"model": "openai/gpt-5.4"})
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


@pytest.mark.parametrize(
    ("raise_exc", "expected_stream_state", "expected_error_info"),
    [
        (
            OperationCancelled("call_1"),
            "cancelled_partial",
            {"error_message": "Operation cancelled by user request", "error_type": "OperationCancelled"},
        ),
        (
            TimeoutError("provider stalled"),
            "failed_partial",
            {"error_message": "provider stalled", "error_type": "TimeoutError"},
        ),
    ],
    ids=["operation_cancelled", "exception"],
)
@pytest.mark.asyncio
async def test_process_chat_turn_terminal_checkpoint_per_exception_type(
    monkeypatch, raise_exc, expected_stream_state, expected_error_info
):
    """Item 2: the single consolidated terminal ``finally`` must checkpoint
    each exit path with the same stream_state + error_info the prior
    three-handler structure produced. ``OperationCancelled`` →
    ``cancelled_partial`` with the cancel wording; a non-cancel ``Exception``
    → ``failed_partial`` with the error's fields.
    """
    agent = Agent(name="DurableAgent", llm_config={"model": "openai/gpt-5.4"})
    context = ExecutionContext(
        call_id="call_1",
        root_call_id="call_1",
        conversation_id="conv_1",
        message_id="message_1",
    )

    async def fake_chat(**_kwargs):
        yield Event.delta(call_id="call_1", content="partial", root_call_id="call_1", seq=2), None
        raise raise_exc

    enqueue = AsyncMock()
    checkpoint = AsyncMock()
    monkeypatch.setattr(agent, "chat", fake_chat)
    monkeypatch.setattr("framework.agents.agent.enqueue_outbox_and_apply", enqueue)
    monkeypatch.setattr("framework.agents.agent.ExecutionService.checkpoint_assistant_message_state", checkpoint)

    with pytest.raises(type(raise_exc)):
        async for _event, _result in agent._process_chat_turn(context):
            pass

    enqueue.assert_awaited_once()
    assert enqueue.await_args.args[0] == HANDLER_RECORD_AGENT_TEXT_SEGMENT
    terminal_calls = [call for call in checkpoint.await_args_list if call.kwargs.get("stream_state") != "streaming"]
    assert len(terminal_calls) == 1, "exactly one terminal checkpoint per interrupted stream"
    assert terminal_calls[0].kwargs["stream_state"] == expected_stream_state
    assert terminal_calls[0].kwargs["content"] == "partial"
    assert terminal_calls[0].kwargs["error_info"] == expected_error_info


@pytest.mark.asyncio
async def test_process_chat_turn_terminal_checkpoint_on_aclose_stream_closed(monkeypatch):
    """Item 2: when the consumer ``aclose()``s the chat-turn generator
    mid-stream (``GeneratorExit`` thrown at the yield point, the same signal
    aclose() raises), the consolidated ``finally`` must checkpoint a
    ``cancelled_partial`` with the StreamClosed wording — matching the prior
    ``finally``-only handler for non-``OperationCancelled`` interrupts.
    """
    agent = Agent(name="DurableAgent", llm_config={"model": "openai/gpt-5.4"})
    context = ExecutionContext(
        call_id="call_1",
        root_call_id="call_1",
        conversation_id="conv_1",
        message_id="message_1",
    )

    async def fake_chat(**_kwargs):
        yield Event.delta(call_id="call_1", content="partial", root_call_id="call_1", seq=2), None
        # A second delta the consumer never pulls — it aclose()s first.
        yield Event.delta(call_id="call_1", content="more", root_call_id="call_1", seq=3), None

    begin = AsyncMock()
    checkpoint = AsyncMock()
    monkeypatch.setattr(agent, "chat", fake_chat)
    monkeypatch.setattr("framework.agents.agent.ExecutionService.begin_assistant_message_state", begin)
    monkeypatch.setattr("framework.agents.agent.enqueue_outbox_and_apply", AsyncMock())
    monkeypatch.setattr("framework.agents.agent.ExecutionService.checkpoint_assistant_message_state", checkpoint)

    gen = agent._process_chat_turn(context)
    # Pull the first visible delta (creates the durable streaming row), then
    # close the generator before completion → GeneratorExit at the yield.
    async for _event, _result in gen:
        break
    await gen.aclose()

    terminal_calls = [call for call in checkpoint.await_args_list if call.kwargs.get("stream_state") != "streaming"]
    assert len(terminal_calls) == 1
    assert terminal_calls[0].kwargs["stream_state"] == "cancelled_partial"
    assert terminal_calls[0].kwargs["error_info"] == {
        "error_message": "Stream closed before completion",
        "error_type": "StreamClosed",
    }


@pytest.mark.asyncio
async def test_process_chat_turn_uses_unique_durable_part_per_turn(monkeypatch):
    agent = Agent(name="DurableAgent", llm_config={"model": "openai/gpt-5.4"})
    context = ExecutionContext(
        call_id="call_1",
        root_call_id="call_1",
        conversation_id="conv_1",
        message_id="message_1",
    )

    async def fake_chat(**kwargs):
        active_context = kwargs["context"]
        yield Event.delta(call_id="call_1", content="text", root_call_id="call_1", seq=active_context.next_seq()), None
        yield None, _terminal_payload(final_response="text")

    enqueue = AsyncMock()
    checkpoint = AsyncMock()
    monkeypatch.setattr(agent, "chat", fake_chat)
    monkeypatch.setattr("framework.agents.agent.enqueue_outbox_and_apply", enqueue)
    monkeypatch.setattr("framework.agents.agent.ExecutionService.checkpoint_assistant_message_state", checkpoint)

    results = []
    for _ in range(2):
        async for _event, maybe_result in agent._process_chat_turn(context):
            if maybe_result is not None:
                results.append(maybe_result)

    part_ids = [call.args[1]["part_id"] for call in enqueue.await_args_list]
    assert len(part_ids) == 2
    assert part_ids[0] != part_ids[1]
    assert part_ids[0].startswith("seg_stream_text_0_")
    assert part_ids[1].startswith("seg_stream_text_3_")
    assert [result.durable_text_part_id for result in results] == part_ids


@pytest.mark.asyncio
async def test_complete_or_record_turn_text_outbox_uses_deterministic_part_id(monkeypatch):
    agent = Agent(name="DurableAgent", llm_config={"model": "openai/gpt-5.4"})
    context = ExecutionContext(call_id="call_1", root_call_id="call_1", conversation_id="conv_1")
    turn_result = ChatTurnResult(
        content="visible text",
        tool_calls=[],
        reasoning="",
        content_start_seq=7,
        reasoning_start_seq=None,
    )
    enqueued: list[dict] = []

    async def _enqueue(_handler: str, payload: dict):
        enqueued.append(payload)

    monkeypatch.setattr("framework.agents.agent.enqueue_outbox", _enqueue)

    outbox_part_id = _segment_part_id(context, "outbox_text", turn_result.content_start_seq)

    await agent._complete_or_record_turn_text(
        context=context,
        parent_call_id=None,
        turn_result=turn_result,
        phase="pre-tool",
        use_outbox=True,
        outbox_part_id=outbox_part_id,
    )
    await agent._complete_or_record_turn_text(
        context=context,
        parent_call_id=None,
        turn_result=turn_result,
        phase="pre-tool",
        use_outbox=True,
        outbox_part_id=outbox_part_id,
    )

    part_ids = [payload["part_id"] for payload in enqueued]
    assert len(part_ids) == 2
    assert part_ids[0] == part_ids[1]
    assert part_ids[0].startswith("seg_outbox_text_7_")


@pytest.mark.asyncio
async def test_complete_or_record_turn_text_outbox_requires_part_id():
    agent = Agent(name="DurableAgent", llm_config={"model": "openai/gpt-5.4"})
    context = ExecutionContext(call_id="call_1", root_call_id="call_1", conversation_id="conv_1")
    turn_result = ChatTurnResult(
        content="visible text",
        tool_calls=[],
        reasoning="",
        content_start_seq=7,
        reasoning_start_seq=None,
    )

    with pytest.raises(ValueError, match="outbox_part_id is required"):
        await agent._complete_or_record_turn_text(
            context=context,
            parent_call_id=None,
            turn_result=turn_result,
            phase="pre-tool",
            use_outbox=True,
        )


@pytest.mark.asyncio
async def test_complete_or_record_turn_text_enqueues_under_same_part_id_when_durable_row_missing(monkeypatch):
    """Durable UPDATE miss must NOT write a fresh ``seg_<uuid>`` row.

    The miss is the forced-final fallback racing a not-yet-applied pre-tool
    outbox write: ``durable_text_part_id`` is that pending write's part id.
    Writing a fresh segment here would duplicate the answer once the lagging
    inline-apply lands. Instead the fallback must re-enqueue under the SAME
    part id so the unique-constraint collision absorbs whichever lands second.
    """
    agent = Agent(name="DurableAgent", llm_config={"model": "openai/gpt-5.4"})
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
    enqueue = AsyncMock()
    monkeypatch.setattr("framework.agents.agent.ExecutionService.checkpoint_assistant_message_state", checkpoint)
    monkeypatch.setattr("framework.agents.agent.ExecutionService.record_agent_text_segment", record_text)
    monkeypatch.setattr("framework.agents.agent.enqueue_outbox", enqueue)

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
        reflection_forced_final=None,
        reflection_rejected_count=None,
    )
    record_text.assert_not_awaited()  # no fresh seg_<uuid> duplicate
    enqueue.assert_awaited_once()
    _handler, payload = enqueue.await_args.args
    assert payload["part_id"] == "seg_missing"
    assert payload["content"] == "visible text"
    assert payload["seq"] == 7
    # Carries the terminal completed state so winning a PK race against a
    # still-in-flight streaming begin leaves a coherent row, not one stuck
    # in ``streaming``.
    assert payload["status"] == "completed"
    assert payload["extra_metadata"]["stream_state"] == "completed"
    assert payload["extra_metadata"]["partial"] is False
    assert payload["reflection_forced_final"] is None
    assert payload["reflection_rejected_count"] is None


@pytest.mark.asyncio
async def test_complete_or_record_turn_text_marks_failed_partial_on_checkpoint_error(monkeypatch):
    """When the completion checkpoint raises but the durable row exists,
    we MUST NOT fall through to ``_record_agent_text_segment_safe`` — that would
    leave the original row stuck in ``streaming`` state AND create a
    second row with identical content (timeline reconstruction would see
    both). Instead, mark the durable row ``failed_partial`` so timeline
    rendering has a coherent terminal state, and skip the fallback write.
    """
    agent = Agent(name="DurableAgent", llm_config={"model": "openai/gpt-5.4"})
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
    agent = Agent(name="DurableAgent", llm_config={"model": "openai/gpt-5.4"})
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
    agent = Agent(name="DurableAgent", llm_config={"model": "openai/gpt-5.4"})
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
async def test_streamed_reasoning_falls_back_when_terminal_payload_lacks_summary(monkeypatch):
    """Private reasoning deltas stay out of visible text even if metadata casing drifts."""
    agent = Agent(name="ReasoningAgent", llm_config={"model": "openai/gpt-5.4"})
    context = ExecutionContext(
        call_id="call_1",
        root_call_id="call_1",
        conversation_id="conv_1",
        message_id="message_1",
    )

    reasoning_meta = EventMetadata(content_type="Reasoning")

    async def fake_chat(**_kwargs):
        # Two reasoning chunks. Treat the private channel fail-closed if casing drifts.
        yield (
            Event.delta(call_id="call_1", content="Think", root_call_id="call_1", seq=1, metadata=reasoning_meta),
            None,
        )
        yield Event.delta(call_id="call_1", content="ing.", root_call_id="call_1", seq=2, metadata=reasoning_meta), None
        # Visible text follows so the turn isn't reasoning-only.
        yield Event.delta(call_id="call_1", content="Answer.", root_call_id="call_1", seq=3), None
        # Terminal payload with NO ``reasoning_summary`` — the case bug-bot
        # flagged. Without the buffer fallback, ``turn_reasoning`` would be
        # reset to "" here, losing "Thinking.".
        yield None, _terminal_payload(final_response="Answer.")

    monkeypatch.setattr(agent, "chat", fake_chat)
    monkeypatch.setattr("framework.agents.agent.ExecutionService.begin_assistant_message_state", AsyncMock())
    monkeypatch.setattr("framework.agents.agent.enqueue_outbox_and_apply", AsyncMock())
    monkeypatch.setattr("framework.agents.agent.ExecutionService.checkpoint_assistant_message_state", AsyncMock())

    result: ChatTurnResult | None = None
    async for _event, maybe_result in agent._process_chat_turn(context):
        if maybe_result is not None:
            result = maybe_result

    assert result is not None
    assert result.reasoning == "Thinking."
    assert result.content == "Answer."


@pytest.mark.asyncio
async def test_streamed_reasoning_overridden_by_terminal_payload_summary(monkeypatch):
    """When the terminal payload DOES carry ``reasoning_summary``, that wins over
    the streamed buffer — the server-side aggregation is more authoritative."""
    agent = Agent(name="ReasoningAgent", llm_config={"model": "openai/gpt-5.4"})
    context = ExecutionContext(
        call_id="call_1",
        root_call_id="call_1",
        conversation_id="conv_1",
        message_id="message_1",
    )

    reasoning_meta = EventMetadata(content_type="reasoning")

    async def fake_chat(**_kwargs):
        yield (
            Event.delta(call_id="call_1", content="raw chunk", root_call_id="call_1", seq=1, metadata=reasoning_meta),
            None,
        )
        yield Event.delta(call_id="call_1", content="Answer.", root_call_id="call_1", seq=2), None
        yield None, _terminal_payload(final_response="Answer.", reasoning_summary="Polished summary.")

    monkeypatch.setattr(agent, "chat", fake_chat)
    monkeypatch.setattr("framework.agents.agent.ExecutionService.begin_assistant_message_state", AsyncMock())
    monkeypatch.setattr("framework.agents.agent.enqueue_outbox_and_apply", AsyncMock())
    monkeypatch.setattr("framework.agents.agent.ExecutionService.checkpoint_assistant_message_state", AsyncMock())

    result: ChatTurnResult | None = None
    async for _event, maybe_result in agent._process_chat_turn(context):
        if maybe_result is not None:
            result = maybe_result

    assert result is not None
    assert result.reasoning == "Polished summary."


class _InterruptingStream:
    def __init__(self, exc: BaseException):
        self._exc = exc
        self._chunks = [
            _content_chunk("Here is your magazine: "),
            _content_chunk("<magazine><section>Partial body that never "),
            _content_chunk("finishes because the provider "),
        ]
        self._index = 0
        self.aclose_called = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._index < len(self._chunks):
            chunk = self._chunks[self._index]
            self._index += 1
            return chunk
        # Stream stalls / is cancelled before </magazine> arrives.
        raise self._exc

    async def aclose(self):
        self.aclose_called = True


class _MidArtifactInterruptLLMService:
    """LLM service whose stream dies mid-``<magazine>``.

    Returns a stream that yields the opening artifact tag + partial body, then
    raises ``exc`` (an idle-timeout or a cancel) before the closing tag.
    Records explicit ``aclose()`` calls so the test can prove PR #44's
    ``aclosing`` slot teardown still runs.
    """

    def __init__(self, exc: BaseException):
        self.stream = _InterruptingStream(exc)
        self.llm_config = {"model": "gpt-5.4", "temperature": 0.0}

    async def create_response(self, **_kwargs):
        return self.stream

    @property
    def aclosed(self) -> bool:
        return self.stream.aclose_called


def _install_agent_artifact_fakes(monkeypatch, *, artifact_id: str) -> dict:
    captured: dict = {"states": [], "content": None}

    async def fake_create_artifact(
        *,
        conversation_id: str,
        artifact_type: str,
        content: dict,
        created_by_part_id: str,
        artifact_id: str | None = None,
        state: dict | None = None,
        validate_content: bool = True,
    ):
        return SimpleNamespace(id=artifact_id or captured["artifact_id"], content=content, state=state or {})

    async def fake_update_artifact_content(
        *, artifact_id: str, content: dict, updated_by_part_id: str, validate_content: bool = True
    ):
        captured["content"] = content
        return SimpleNamespace(id=artifact_id, content=content, state={})

    async def fake_update_artifact_state(artifact_id: str, state: dict):
        captured["states"].append(state)
        return SimpleNamespace(id=artifact_id, state=state)

    captured["artifact_id"] = artifact_id
    monkeypatch.setattr(
        "framework.streaming.artifact_middleware.ArtifactService.create_artifact",
        fake_create_artifact,
    )
    monkeypatch.setattr(
        "framework.streaming.artifact_middleware.ArtifactService.update_artifact_content",
        fake_update_artifact_content,
    )
    monkeypatch.setattr(
        "framework.streaming.artifact_middleware.ArtifactService.update_artifact_state",
        fake_update_artifact_state,
    )
    return captured


async def _persistence_failure_stream():
    yield _content_chunk("Before the draft: ")
    yield _content_chunk("<report><title>Hi</title><content>Hello</content></report> after the draft.")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "failure_reason"),
    [
        pytest.param(SQLAlchemyError("db write failed"), "artifact_persistence_failed", id="sqlalchemy"),
        pytest.param(RuntimeError("tenant context unavailable"), "artifact_finalization_failed", id="runtime"),
    ],
)
async def test_streaming_artifact_finalization_failure_continues_with_trailing_prose(
    monkeypatch,
    failure: Exception,
    failure_reason: str,
):
    captured = _install_agent_artifact_fakes(monkeypatch, artifact_id="art_finalize")
    update_artifact_content_state_with_context = AsyncMock(side_effect=failure)
    create_artifact_with_context = AsyncMock()

    monkeypatch.setattr(
        "framework.streaming.artifact_middleware.ArtifactService.update_artifact_content_state_with_context",
        update_artifact_content_state_with_context,
    )
    monkeypatch.setattr(
        "framework.streaming.artifact_middleware.ArtifactService.create_artifact_with_context",
        create_artifact_with_context,
    )

    llm_service = SimpleNamespace(
        create_response=AsyncMock(return_value=_persistence_failure_stream()),
    )
    agent = Agent(name="ArtifactPersistenceAgent", llm_service=llm_service, llm_config={"model": "openai/gpt-5.4"})
    context = ExecutionContext(
        call_id="call_finalize",
        root_call_id="call_finalize",
        conversation_id="conv_finalize",
        message_id="message_finalize",
    )

    terminal_payloads: list[ChatTurnPayload] = []
    async for _event, payload in agent.chat(
        messages=[{"role": "user", "content": "draft a report"}],
        context=context,
        allowed_artifact_types=frozenset({"report"}),
    ):
        if payload is not None:
            terminal_payloads.append(payload)

    assert len(terminal_payloads) == 1
    final_response = terminal_payloads[0].final_response
    error_marker_start = final_response.index('<artifact-marker type="report" id="art_finalize" stream_status="error"')
    assert final_response.index("Before the draft: ") < error_marker_start
    assert error_marker_start < final_response.index(" after the draft.")
    assert f'failure_reason="{failure_reason}"' in final_response[error_marker_start:]
    assert captured["states"][-1]["stream_status"] == "error"
    assert captured["states"][-1]["failure_reason"] == failure_reason
    create_artifact_with_context.assert_not_awaited()


@pytest.mark.asyncio
async def test_streaming_artifact_missing_active_row_does_not_fall_back_to_create(monkeypatch):
    middleware = ArtifactMiddleware(
        conversation_id="conv_missing", message_id="msg_missing", allowed_artifact_types=frozenset({"report"})
    )
    middleware.in_tag = True
    middleware.tag_type = "report"
    middleware.tag_start = "<report>"
    middleware.active_artifact_id = "art_missing"
    middleware.current_artifact_stream_status = "executing"

    update_artifact_content_state_with_context = AsyncMock(return_value=None)
    create_artifact = AsyncMock()
    monkeypatch.setattr(
        "framework.streaming.artifact_middleware.ArtifactService.update_artifact_content_state_with_context",
        update_artifact_content_state_with_context,
    )
    monkeypatch.setattr(
        "framework.streaming.artifact_middleware.ArtifactService.create_artifact_with_context",
        create_artifact,
    )

    with pytest.raises(ArtifactFinalizationError, match="disappeared during finalization"):
        await middleware._finalize_streaming_artifact("<report><title>Hi</title><content>Hello</content></report>")

    create_artifact.assert_not_awaited()


@pytest.mark.asyncio
async def test_streaming_progress_skips_full_partial_parse_between_byte_intervals(monkeypatch):
    parse_calls = 0

    async def fake_update_artifact_content(**_kwargs):
        return SimpleNamespace(id="art_partial_parse", content={"subject": "Hi"}, state={})

    monkeypatch.setattr(
        "framework.streaming.artifact_middleware.ArtifactService.update_artifact_content",
        fake_update_artifact_content,
    )

    middleware = ArtifactMiddleware(
        conversation_id="conv_partial_parse",
        message_id="msg_partial_parse",
        allowed_artifact_types=frozenset({"report"}),
    )
    middleware.in_tag = True
    middleware.tag_type = "report"
    middleware.tag_start = "<report>"
    middleware.active_artifact_id = "art_partial_parse"
    middleware.current_artifact_stream_status = "executing"
    middleware.artifact_execution_marked = True
    middleware.buffer = "<report><title>Hi"

    def fake_parse(_artifact_type: str, _artifact_xml: str) -> dict:
        nonlocal parse_calls
        parse_calls += 1
        return {"subject": "Hi"}

    monkeypatch.setattr(middleware, "_parse_partial_streaming_artifact_content", fake_parse)

    assert await middleware._emit_streaming_progress_marker_if_needed()
    assert parse_calls == 1

    middleware.buffer += "!"
    assert await middleware._emit_streaming_progress_marker_if_needed() == ""
    assert parse_calls == 1


@pytest.mark.parametrize(
    ("exc", "expected_status"),
    [
        (StreamIdleTimeout("gpt-5.4", 30.0, "inter_chunk"), "error"),
        (OperationCancelled("call_c4"), "cancelled"),
        (asyncio.CancelledError(), "cancelled"),
    ],
    ids=["idle_timeout", "operation_cancelled", "cancelled_error"],
)
@pytest.mark.asyncio
async def test_c4_stream_interrupt_mid_artifact_marks_terminal_status_and_acloses(
    monkeypatch,
    exc,
    expected_status,
):
    """C4: an idle-timeout / cancel mid-``<magazine>`` must drive the streaming
    artifact to a terminal status (no leaked ``in_progress``/``executing``),
    clean middleware state, re-raise the original, and still aclose the stream
    (compose with PR #44's ``contextlib.aclosing`` slot release)."""
    captured = _install_agent_artifact_fakes(monkeypatch, artifact_id="art_c4")
    llm = _MidArtifactInterruptLLMService(exc)
    agent = Agent(name="C4Agent", llm_service=llm, llm_config={"model": "openai/gpt-5.4"})
    context = ExecutionContext(
        call_id="call_c4",
        root_call_id="call_c4",
        conversation_id="conv_c4",
        message_id="message_c4",
    )

    events = []
    with pytest.raises(type(exc)):
        async for event, payload in agent.chat(
            messages=[{"role": "user", "content": "make a magazine"}],
            context=context,
            allowed_artifact_types=frozenset({"magazine"}),
        ):
            assert payload is None  # cancel mid-stream never reaches the terminal payload
            events.append(event)

    # PR #44 composition: the stream was aclose()d on the cancel/timeout path.
    assert llm.aclosed is True, "stream not aclose()d — PR #44 slot teardown regressed"

    # The streaming artifact reached a terminal state — not stuck in
    # in_progress/executing (the spinner-never-clears leak C4 fixes).
    assert captured["states"], "rescue_on_exception did not run on the cancel/timeout path"
    final_state = captured["states"][-1]
    assert final_state.get("stream_status") == expected_status
    assert "failure_reason" in final_state
    assert all(s.get("stream_status") != "in_progress" for s in captured["states"][-1:])
    assert final_state.get("stream_status") not in {"in_progress", "executing"}

    emitted_text = "".join(
        event.content for event in events if event.type == EventType.DELTA and isinstance(event.content, str)
    )
    assert f'stream_status="{expected_status}"' in emitted_text
    assert emitted_text.rfind(f'stream_status="{expected_status}"') > emitted_text.rfind('stream_status="in_progress"')


@pytest.mark.asyncio
async def test_c4_process_chat_turn_checkpoints_terminal_artifact_marker_on_interrupt(monkeypatch):
    """The durable assistant row must also receive the rescue error marker.

    Otherwise refresh/reload paths reconstruct the message from stale
    ``in_progress`` marker text even though the artifact row itself is terminal.
    """
    captured = _install_agent_artifact_fakes(monkeypatch, artifact_id="art_c4_durable")
    exc = StreamIdleTimeout("gpt-5.4", 30.0, "inter_chunk")
    agent = Agent(
        name="C4Agent", llm_service=_MidArtifactInterruptLLMService(exc), llm_config={"model": "openai/gpt-5.4"}
    )
    context = ExecutionContext(
        call_id="call_c4_durable",
        root_call_id="call_c4_durable",
        conversation_id="conv_c4_durable",
        message_id="message_c4_durable",
    )
    begin = AsyncMock()
    checkpoint = AsyncMock()
    monkeypatch.setattr("framework.agents.agent.ExecutionService.begin_assistant_message_state", begin)
    monkeypatch.setattr("framework.agents.agent.enqueue_outbox_and_apply", AsyncMock())
    monkeypatch.setattr("framework.agents.agent.ExecutionService.checkpoint_assistant_message_state", checkpoint)

    emitted_text_parts = []
    with pytest.raises(StreamIdleTimeout):
        async for event, _result in agent._process_chat_turn(context, allowed_artifact_types=frozenset({"magazine"})):
            if event is not None and event.type == EventType.DELTA and isinstance(event.content, str):
                emitted_text_parts.append(event.content)

    assert captured["states"][-1].get("stream_status") == "error"
    emitted_text = "".join(emitted_text_parts)
    assert 'stream_status="error"' in emitted_text

    failed_calls = [call for call in checkpoint.await_args_list if call.kwargs.get("stream_state") == "failed_partial"]
    assert failed_calls
    failed_content = failed_calls[-1].kwargs["content"]
    assert 'stream_status="error"' in failed_content
    assert failed_content.rfind('stream_status="error"') > failed_content.rfind('stream_status="in_progress"')


@pytest.mark.asyncio
async def test_c4_rescue_failure_preserves_original_stream_exception(monkeypatch):
    """A best-effort rescue failure must not replace the stream exception.

    ``_process_chat_turn`` classifies stream interrupts by the original
    exception type; if rescue raises instead, a timeout/cancel can be recorded
    as the wrong terminal state.
    """
    _install_agent_artifact_fakes(monkeypatch, artifact_id="art_c4_rescue_failure")
    exc = StreamIdleTimeout("gpt-5.4", 30.0, "inter_chunk")
    agent = Agent(
        name="C4Agent", llm_service=_MidArtifactInterruptLLMService(exc), llm_config={"model": "openai/gpt-5.4"}
    )
    context = ExecutionContext(
        call_id="call_c4_rescue_failure",
        root_call_id="call_c4_rescue_failure",
        conversation_id="conv_c4_rescue_failure",
        message_id="message_c4_rescue_failure",
    )

    async def broken_rescue(_self, _exc):
        raise AssertionError("rescue bug")

    monkeypatch.setattr(
        "framework.streaming.artifact_middleware.ArtifactMiddleware.rescue_on_exception",
        broken_rescue,
    )

    with pytest.raises(StreamIdleTimeout) as exc_info:
        async for _event, _result in agent._process_chat_turn(context):
            pass

    assert exc_info.value is exc


@pytest.mark.asyncio
async def test_c4_rescue_cancellation_preserves_original_stream_exception(monkeypatch):
    """A fresh ``CancelledError`` from the rescue must not replace ``stream_exc``.

    The rescue runs while a cancel/idle-timeout is already pending, so it can
    raise a fresh ``CancelledError``. If that escaped, the original
    ``StreamIdleTimeout`` identity that ``_process_chat_turn`` branches on
    (``cancelled_partial`` vs ``failed_partial``) would be lost. ``GeneratorExit``
    is the one exception the rescue must NOT absorb — see
    ``test_c4_rescue_generator_exit_propagates_the_close_signal``.
    """
    rescue_exc = asyncio.CancelledError()
    _install_agent_artifact_fakes(monkeypatch, artifact_id="art_c4_base_exc")
    exc = StreamIdleTimeout("gpt-5.4", 30.0, "inter_chunk")
    agent = Agent(
        name="C4Agent", llm_service=_MidArtifactInterruptLLMService(exc), llm_config={"model": "openai/gpt-5.4"}
    )
    context = ExecutionContext(
        call_id="call_c4_base_exc",
        root_call_id="call_c4_base_exc",
        conversation_id="conv_c4_base_exc",
        message_id="message_c4_base_exc",
    )

    async def base_exc_rescue(_self, _exc):
        raise rescue_exc

    monkeypatch.setattr(
        "framework.streaming.artifact_middleware.ArtifactMiddleware.rescue_on_exception",
        base_exc_rescue,
    )

    with pytest.raises(StreamIdleTimeout) as exc_info:
        async for _event, _result in agent._process_chat_turn(context):
            pass

    assert exc_info.value is exc
    assert not isinstance(exc_info.value, asyncio.CancelledError)


@pytest.mark.asyncio
async def test_c4_rescue_generator_exit_propagates_the_close_signal(monkeypatch):
    """A close (``GeneratorExit``) during the rescue propagates as itself.

    The old broad catch swallowed it and re-raised the original idle-timeout,
    handing ``aclose()`` a foreign exception — the "async generator ignored
    GeneratorExit" run error users hit on long reasoning streams.
    """
    _install_agent_artifact_fakes(monkeypatch, artifact_id="art_c4_gen_exit")
    exc = StreamIdleTimeout("gpt-5.4", 30.0, "inter_chunk")
    agent = Agent(
        name="C4CloseAgent", llm_service=_MidArtifactInterruptLLMService(exc), llm_config={"model": "openai/gpt-5.4"}
    )
    context = ExecutionContext(
        call_id="call_c4_gen_exit",
        root_call_id="call_c4_gen_exit",
        conversation_id="conv_c4_gen_exit",
        message_id="message_c4_gen_exit",
    )

    async def closing_rescue(_self, _exc):
        raise GeneratorExit()

    monkeypatch.setattr(
        "framework.streaming.artifact_middleware.ArtifactMiddleware.rescue_on_exception",
        closing_rescue,
    )

    with pytest.raises(GeneratorExit):
        async for _event, _result in agent._process_chat_turn(context):
            pass


@pytest.mark.asyncio
@pytest.mark.parametrize("repair_succeeds", [True, False])
@pytest.mark.parametrize("mixed_tool_call", [False, True])
@pytest.mark.parametrize("forced_final", [False, True])
async def test_invalid_generated_artifact_returns_private_feedback_and_repairs_or_stops_without_exposing_error(
    monkeypatch, repair_succeeds, mixed_tool_call, forced_final
):
    import json

    from framework.agents.response_chain import ResponseChainManager
    from framework.artifacts.specs import normalize_artifact_content

    bad = {
        "mdx": {
            "source": '@surface repair catalog=basic\n@root\n<Filter id="region" label="Region" '
            'rows="{{/rows}}" field="region" kind="select" />',
            "catalog_id": "basic",
        },
        "example_data": {"rows": [{"region": "North"}]},
    }
    good = {
        **bad,
        "mdx": {
            **bad["mdx"],
            "source": bad["mdx"]["source"].replace(
                'kind="select" />',
                'kind="select"><Metric id="count" label="Count" rows="{{/rows}}" aggregate="count" /></Filter>',
            ),
        },
    }
    requests = []
    saved = []
    rows = {}
    persisted_response_ids = []
    prefix = "The chart was successfully created and saved. "

    async def create_response(**kwargs):
        requests.append(copy.deepcopy(kwargs))
        kwargs["response_metadata"]["response_id"] = f"resp_attempt_{len(requests)}"
        content = good if repair_succeeds and len(requests) > 1 else bad

        async def stream():
            if len(requests) == 1:
                yield _content_chunk(f"<draft_artifact_renderer>{json.dumps(good)}</draft_artifact_renderer>")
            if content is bad:
                yield _content_chunk(prefix)
            yield _content_chunk(f"<draft_artifact_renderer>{json.dumps(content)}</draft_artifact_renderer>")
            yield _content_chunk("Ready to save!" if content is bad else "")
            if content is bad and mixed_tool_call:
                yield _tool_call_chunk(call_id="call_rejected", name="send_message", arguments="{}")

        return stream()

    async def save(**kwargs):
        content = normalize_artifact_content(kwargs["artifact_type"], kwargs["content"])
        saved.append(content)
        artifact_id = "art_committed" if len(saved) == 1 else "art_repaired"
        return SimpleNamespace(id=artifact_id, artifact_type="draft_artifact_renderer", content=content, state={})

    async def begin(**data):
        rows[data["part_id"]] = {**data, "replaced": False}

    async def outbox(_handler, data):
        await begin(**data)

    async def checkpoint(**data):
        rows[data["part_id"]].update(data)

    async def supersede(part_id):
        rows[part_id]["replaced"] = True

    async def persist_response_id(_conversation_id, response_id, *_args):
        persisted_response_ids.append(response_id)

    async def clear_response_id(_conversation_id):
        persisted_response_ids.append(None)

    monkeypatch.setattr("framework.streaming.artifact_middleware.ArtifactService.create_artifact_with_context", save)
    monkeypatch.setattr("framework.agents.agent.ExecutionService.begin_assistant_message_state", begin)
    monkeypatch.setattr("framework.agents.agent.ExecutionService.checkpoint_assistant_message_state", checkpoint)
    monkeypatch.setattr("framework.agents.agent.ExecutionService.supersede_assistant_message_state", supersede)
    monkeypatch.setattr("framework.agents.agent.enqueue_outbox_and_apply", outbox)
    monkeypatch.setattr("framework.agents.response_chain.ConversationService.set_last_response_id", persist_response_id)
    monkeypatch.setattr("framework.agents.response_chain.ConversationService.clear_last_response_id", clear_response_id)
    retire_artifacts = AsyncMock()
    monkeypatch.setattr("framework.agents.agent.supersede_streamed_artifacts", retire_artifacts)
    agent = Agent(
        name="RepairAgent",
        llm_service=SimpleNamespace(create_response=create_response),
        llm_config={"model": "openai/gpt-5.4"},
    )
    dispatched_calls = []

    async def dispatch(**kwargs):
        dispatched_calls.extend(kwargs["turn_result"].tool_calls)
        if False:
            yield

    monkeypatch.setattr(agent, "_dispatch_tool_calls", dispatch)
    monkeypatch.setattr(agent, "_record_agent_reasoning_segment_safe", AsyncMock())
    monkeypatch.setattr(agent, "_complete_or_record_turn_text", AsyncMock())
    run_state = _run_state_for_finish_reason()
    run_state.allowed_artifact_types = {"draft_artifact_renderer"}
    run_state.tools = [{"type": "function", "function": {"name": "send_message", "parameters": {"type": "object"}}}]
    outcome = None

    async def run_turns(_input, context, **_kwargs):
        nonlocal outcome
        run_state.response_chain = ResponseChainManager(context, "openai", model="openai/gpt-5.4")
        await run_state.response_chain.record({"response_id": "resp_prior_valid"})
        if forced_final:
            async for event in agent._run_forced_final_turn(context=context, run_state=run_state):
                yield event
        else:
            for _attempt in range(4):
                async for event, result in agent._run_turn(
                    context=context, run_state=run_state, conversation_part_ids_appended_as_continuations=set()
                ):
                    if event is not None:
                        yield event
                    if result is not None:
                        outcome = result
                if outcome != TurnOutcome.CONTINUE:
                    break
        await run_state.response_chain.drain_persistence()

    monkeypatch.setattr(agent, "_do", run_turns)
    with nonpersistent_agent_admission():
        events = [
            event
            async for event in agent.run(
                "Create the region dashboard.",
                call_id="call_repair",
                conversation_id="conv_repair",
                conversation_history=[{"role": "user", "content": "Create the region dashboard."}],
                verbose=True,
            )
        ]
    await run_state.response_chain.drain_persistence()
    assert dispatched_calls == []
    if not forced_final and repair_succeeds:
        assert outcome == TurnOutcome.COMPLETED
    assert len(requests) == (2 if repair_succeeds else 3)
    private_feedback = "\n".join(str(message.get("content", "")) for message in requests[1]["messages"])
    assert "Filter requires child components" in private_feedback
    visible = "\n".join(str(event.content) for event in events if event.type in {EventType.DELTA, EventType.ERROR})
    assert "Filter requires child components" not in visible
    assert "Failed to persist" not in visible
    assert "Ready to save!" not in visible
    assert "<draft_artifact_renderer>" not in visible
    rejected_rows = [row for row in rows.values() if prefix in row["content"]]
    assert len(rejected_rows) == (0 if repair_succeeds else 2)
    assert all(row["replaced"] for row in rejected_rows)
    active_text = "\n".join(row["content"] for row in rows.values() if not row["replaced"])
    assert prefix not in active_text
    assert '<artifact-marker type="draft_artifact_renderer" id="art_committed"' in active_text

    async def public_stream():
        for event in events:
            yield event

    public_events = await collect_events_to_json(public_stream())
    discards = [event for event in public_events if event["metadata"].get("result_segment_discard")]
    assert len(discards) == (1 if repair_succeeds else 3)
    assert all(event["metadata"]["result_segment_discard"] == "call_repair" for event in discards)
    assert all(event["metadata"]["result_segment_start_seq"] < event["seq"] for event in discards)
    assert all(event["metadata"]["result_segment_characters"] >= len(prefix) for event in discards)
    retire_artifacts.assert_not_awaited()
    assert "resp_attempt_1" not in persisted_response_ids
    for request in requests[1:]:
        assert request["tool_choice"] == "none"
        assert "previous_response_id" not in request["response_metadata"]
        response_input = LiteLLMService._messages_to_responses_input(request["messages"], model="openai/gpt-5.4")
        assert not any(item.get("type") in {"function_call", "function_call_output"} for item in response_input)
    terminal_events = [event for event in events if event.type == EventType.END and event.call_id == "call_repair"]
    assert all(prefix not in str(event.content) for event in terminal_events)
    if repair_succeeds:
        assert saved == [good, good]
        assert '<artifact-marker type="draft_artifact_renderer" id="art_repaired"' in visible
        assert len(terminal_events) == 1
        assert (
            terminal_events[0]
            .content["result"]
            .startswith('<artifact-marker type="draft_artifact_renderer" id="art_committed"')
        )
        assert 'id="art_repaired"' in terminal_events[0].content["result"]
        assert persisted_response_ids[-1] == "resp_attempt_2"
    else:
        assert saved == [good]
        assert persisted_response_ids[-1] is None
        errors = [event for event in events if event.type == EventType.ERROR]
        assert [event.content["error_type"] for event in errors] == ["GeneratedContentValidationError"]
        assert errors[0].content["error_message"] == (
            "I couldn't create a valid result after trying to correct it. Please try again."
        )


@pytest.mark.parametrize("repair_attempts", [0, 1])
def test_released_turn_checkpoint_upgrade_preserves_completed_repairs(repair_attempts):
    previous = _run_state_for_finish_reason()
    previous.turn_state.turn = 1
    previous.turn_state.generation_repair_attempts = repair_attempts
    legacy = previous.capture_turn_budget_checkpoint()
    legacy["version"] = 1
    del legacy["generated_artifact_repair_pending"]
    resumed = _run_state_for_finish_reason()
    resumed.restore_turn_budget_checkpoint(legacy)
    assert resumed.turn_state.turn == 1
    assert resumed.turn_state.generation_repair_attempts == repair_attempts
    assert resumed.capture_turn_budget_checkpoint() == {
        **legacy,
        "version": 2,
        "generated_artifact_repair_pending": False,
    }


@pytest.mark.asyncio
async def test_artifact_repair_after_checkpoint_resume_refuses_tool_calls_and_clears_continuation(monkeypatch):
    agent = Agent(name="ArtifactRepairGuard", llm_config={"model": "openai/gpt-5.4"})
    previous = _run_state_for_finish_reason()
    previous.turn_state.turn = 1
    previous.turn_state.generation_repair_attempts = 1
    previous.turn_state.generated_artifact_repair_pending = True
    state = _run_state_for_finish_reason()
    state.restore_turn_budget_checkpoint(previous.capture_turn_budget_checkpoint())
    state.response_chain = SimpleNamespace(record=AsyncMock())
    dispatched = []

    async def provider_turn(_context, **kwargs):
        assert kwargs["params"].tool_choice == "none"
        yield (
            None,
            ChatTurnResult(
                content="",
                tool_calls=[{"id": "call_unrequested_edit", "function": {"name": "edit_file", "arguments": "{}"}}],
                reasoning=None,
                content_start_seq=None,
                reasoning_start_seq=None,
            ),
        )

    async def dispatch(**kwargs):
        dispatched.extend(kwargs["turn_result"].tool_calls)
        if False:
            yield

    monkeypatch.setattr(agent, "_process_chat_turn", provider_turn)
    monkeypatch.setattr(agent, "_dispatch_tool_calls", dispatch)
    context = ExecutionContext(call_id="repair_guard", root_call_id="repair_guard")
    results = [
        result
        async for result in agent._run_turn(
            context=context, run_state=state, conversation_part_ids_appended_as_continuations=set()
        )
    ]
    assert dispatched == []
    state.response_chain.record.assert_awaited_once_with({})
    event, outcome = results[-1]
    assert outcome == TurnOutcome.FAIL
    assert event is not None and event.type == EventType.ERROR
    assert event.content["error_type"] == "GeneratedContentValidationError"
    assert event.content["error_message"] == (
        "I couldn't create a valid result after trying to correct it. Please try again."
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("revision", [False, True])
async def test_streaming_validation_failure_ends_partial_state_and_gives_agent_the_same_id_to_repair(
    monkeypatch, revision
):
    from framework.artifacts.specs import ArtifactContentValidationError, normalize_artifact_content

    with pytest.raises(ArtifactContentValidationError) as invalid:
        normalize_artifact_content("report", {"content": None})
    captured = _install_agent_artifact_fakes(monkeypatch, artifact_id="art_repair_stream")
    if revision:
        artifact = SimpleNamespace(id="art_repair_stream", content={"title": "Saved", "content": "Keep this"})

        async def reusable_artifact(*_args, **_kwargs):
            return artifact, False

        async def update_state(*, artifact_id, state):
            captured["states"].append(state)
            artifact.state = state
            return artifact

        monkeypatch.setattr(ArtifactMiddleware, "_get_reusable_artifact", reusable_artifact)
        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.update_artifact_state", update_state
        )

    async def stream():
        async for chunk in _persistence_failure_stream():
            if revision:
                chunk.choices[0].delta.content = chunk.choices[0].delta.content.replace(
                    "<report>", '<report id="art_repair_stream">'
                )
            yield chunk

    monkeypatch.setattr(
        "framework.streaming.artifact_middleware.ArtifactService.update_artifact_content_state_with_context",
        AsyncMock(side_effect=invalid.value),
    )
    agent = Agent(
        name="StreamingRepairAgent",
        llm_service=SimpleNamespace(create_response=AsyncMock(return_value=stream())),
        llm_config={"model": "openai/gpt-5.4"},
    )
    context = ExecutionContext(
        call_id="call_repair_stream", root_call_id="call_repair_stream", conversation_id="conv_repair_stream"
    )
    items = [
        item
        async for item in agent.chat(
            messages=[{"role": "user", "content": "Draft a report."}],
            context=context,
            allowed_artifact_types=frozenset({"report"}),
        )
    ]
    payload = next(payload for _event, payload in items if payload is not None)
    assert captured["states"][-1]["stream_status"] == "error"
    assert captured["states"][-1]["failure_reason"] == ("revision_failed" if revision else "artifact_content_invalid")
    if revision:
        assert artifact.content == {"title": "Saved", "content": "Keep this"}
        assert captured["states"][-1]["revision_failure_reason"] == "artifact_content_invalid"
    assert "art_repair_stream" in payload.generation_feedback
    assert "Revise that same ID" in payload.generation_feedback
    assert "after the draft" not in payload.final_response
    assert "Validation issues" not in payload.final_response
    assert "Failed to persist" not in payload.final_response
    assert all(
        event.content.get("state", {}).get("stream_status") != "error"
        for event, _payload in items
        if event is not None and isinstance(event.content, dict)
    )
