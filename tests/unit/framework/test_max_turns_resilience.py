"""Meaningful turn-loop retry, exhaustion, and terminal persistence contracts."""

import asyncio
import dataclasses
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import litellm
import pytest

from agentflow_core.agents import agent as agent_module, turn_diagnostics, turn_loop
from agentflow_core.agents._models import (
    ChatTurnPayload,
    ChatTurnResult,
    RuntimeContextInvariants,
    TurnOutcome,
    TurnState,
    _RunState,
)
from agentflow_core.agents._turn_budget_note import (
    append_turn_budget_note,
    build_turn_budget_note,
    remove_turn_budget_note,
)
from agentflow_core.agents.agent import Agent
from agentflow_core.agents.sub_agent import SubAgent
from agentflow_core.cancellation import OperationCancelled
from agentflow_core.context.message_roles import USER_TURN_STARTED_AT_KEY, MessageRole
from agentflow_core.execution.runtime_context import AgentInvocationMode, RuntimeContext
from agentflow_core.execution.trace_phases import TracePhase, is_trace_phase_event
from agentflow_core.llm.litellm_service import StreamIdleTimeout
from agentflow_core.llm.providers.errors import ProviderRateLimitError
from agentflow_core.memory_policy import MemoryPolicy
from agentflow_core.model_requests.message_seq import SEQ_KEY, message_seq
from agentflow_core.model_requests.response_formats import strict_json_schema
from agentflow_core.models.call_overrides import LLMCallOverrides
from agentflow_core.models.executable import Event, EventMetadata, EventType, ExecutionContext
from agentflow_core.models.turn_budget import TurnBudget
from agentflow_core.request_capture import _sends_a_window_no_root_rebuild_reproduces
from tests.fixtures.nonpersistent_agent import no_prompt_block_sources, nonpersistent_agent_admission  # noqa: F401
from tests.fixtures.turn_steps import ScriptedTurnSteps

pytestmark = pytest.mark.usefixtures("no_prompt_block_sources")


def _context(*, persist_trace_phases: bool = False) -> ExecutionContext:
    # ``conversation_id=None`` keeps the real code paths but skips DB writes
    # (segment persistence is gated on a conversation id); the ``_run_turn``
    # control flow still executes.
    return ExecutionContext(
        call_id="root_call_1",
        root_call_id="root_call_1",
        conversation_history=[],
        persist_trace_phases=persist_trace_phases,
    )


# This helper is intentionally hoisted before _FailingStreamLLM. The emitted
# provider shape remains delta.tool_calls; the kwarg is distinct because the
# shadowed helper on es/main declared tool_calls twice and could not import.
def _stream_chunk(
    *,
    content: str | None = None,
    delta_tool_calls: list[SimpleNamespace] | None = None,
    reasoning_content: str | None = None,
    finish_reason: str | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                delta=SimpleNamespace(
                    content=content,
                    tool_calls=delta_tool_calls,
                    reasoning_content=reasoning_content,
                ),
                finish_reason=finish_reason,
            )
        ]
    )


def _tool_call_delta(name: str, *, call_id: str = "call_lookup", arguments: str = "{}") -> SimpleNamespace:
    return SimpleNamespace(
        index=0,
        id=call_id,
        function=SimpleNamespace(name=name, arguments=arguments),
    )


def _run_state(*, max_turns: int, response_format: dict | None = None) -> _RunState:
    return _RunState(
        request_context=RuntimeContext(
            memory_enabled=True, agent_invocation_mode=AgentInvocationMode.DIRECT, memory_policy=MemoryPolicy()
        ),
        executor=SimpleNamespace(),
        params=LLMCallOverrides(response_format=response_format),
        system_messages=[],
        tools=[],
        injection_invariants=RuntimeContextInvariants(),
        max_turns=max_turns,
        turn_state=TurnState(),
        llmobs_handle=None,
        execution_start=agent_module.time.perf_counter(),
    )


def _chat_turn_result(
    context: ExecutionContext,
    content: str,
    *,
    tool_calls: list[dict] | None = None,
) -> ChatTurnResult:
    return ChatTurnResult(
        content=content,
        tool_calls=tool_calls or [],
        reasoning="",
        content_start_seq=context.next_seq(),
        reasoning_start_seq=None,
        finish_reason="tool_calls" if tool_calls else "stop",
    )


@pytest.mark.parametrize(
    ("response_format", "content", "visible_content", "persisted_content", "error_type"),
    [
        (
            strict_json_schema("workflow_response", properties={"answer": {"type": "string"}}),
            '{"answer":"done"}',
            ['{"answer":"done"}'],
            [("final", '{"answer":"done"}')],
            None,
        ),
        (
            strict_json_schema("workflow_response", properties={"answer": {"type": "string"}}),
            '{"answer":3}',
            [],
            [],
            "ResponseFormatValidationError",
        ),
        (
            {"type": "json_object"},
            '{"letters":["A","B"]}',
            ['{"letters":["A","B"]}'],
            [("final", '{"letters":["A","B"]}')],
            None,
        ),
        (
            strict_json_schema("workflow_response", properties={"answer": {"type": "string"}}),
            ['{"answer":3}', '{"answer":"repaired"}'],
            ['{"answer":"repaired"}'],
            [("final", '{"answer":"repaired"}')],
            None,
        ),
        ({"type": "json_object"}, '["A","B"]', [], [], "ResponseFormatValidationError"),
        ({"type": "json_object"}, "Here is your answer.", [], [], "ResponseFormatValidationError"),
        ({"type": "json_object"}, '```json\n{"answer":"done"}\n```', [], [], "ResponseFormatValidationError"),
    ],
)
@pytest.mark.parametrize("stream", [True, False], ids=["streaming", "non_streaming"])
@pytest.mark.asyncio
async def test_structured_final_response_is_validated_before_publish(
    monkeypatch,
    turn_steps,
    response_format,
    content,
    visible_content,
    persisted_content,
    error_type,
    stream,
):
    agent = Agent(name="StructuredAgent", max_turns=1, llm_config={"model": "openai/gpt-5.4"}, turn_steps=turn_steps)
    context = _context()
    context.stream = stream
    run_state = _run_state(max_turns=1, response_format=response_format)
    calls: list[tuple[bool, str | dict | None]] = []
    candidate_results: list[ChatTurnResult] = []

    async def _candidate_turn(request):  # noqa: ANN001, ANN202
        context = request.context
        durable_stream = request.durable_stream
        params = request.params
        candidate = content[min(len(calls), len(content) - 1)] if isinstance(content, list) else content
        calls.append((durable_stream, params.tool_choice))
        yield (
            Event.delta(
                call_id=context.call_id,
                content=candidate,
                root_call_id=context.root_call_id,
                seq=context.next_seq(),
            ),
            None,
        )
        turn_result = _chat_turn_result(context, candidate)
        candidate_results.append(turn_result)
        yield None, turn_result

    turn_steps.model_turn_script = _candidate_turn

    events = [event async for event in agent._run_turn_loop(context=context, run_state=run_state)]

    visible_deltas = [event for event in events if event.type == EventType.DELTA]
    assert [event.content for event in visible_deltas] == visible_content
    assert turn_steps.final_records == persisted_content
    attempts = len(content) if isinstance(content, list) else 3 if error_type else 1
    assert calls == [(False, None)] + [(False, "none")] * (attempts - 1)
    if visible_deltas:
        assert visible_deltas[0].metadata.additional_data["structured_result"] is True
        assert visible_deltas[0].seq == candidate_results[-1].content_start_seq
        publish_index = events.index(visible_deltas[0])
        persist_start_index = next(
            index
            for index, event in enumerate(events)
            if event.type == EventType.START and event.content.get("name") == "persist_final_response"
        )
        persist_end_index = next(
            index
            for index, event in enumerate(events)
            if event.type == EventType.END
            and event.metadata.additional_data.get("phase_name") == "persist_final_response"
        )
        assert persist_start_index < publish_index < persist_end_index
    errors = [event for event in events if event.type == EventType.ERROR]
    assert [event.content["error_type"] for event in errors] == ([error_type] if error_type else [])


@pytest.mark.asyncio
async def test_structured_final_is_not_published_when_persistence_fails(monkeypatch):
    response_format = strict_json_schema("workflow_response", properties={"answer": {"type": "string"}})
    steps = ScriptedTurnSteps(write_transcripts=True)
    agent = Agent(name="StructuredAgent", max_turns=1, llm_config={"model": "openai/gpt-5.4"}, turn_steps=steps)
    context = _context()
    context.conversation_id = "conv_structured"
    run_state = _run_state(max_turns=1, response_format=response_format)

    async def _candidate_turn(request):  # noqa: ANN001, ANN202
        context = request.context
        content = '{"answer":"done"}'
        yield None, _chat_turn_result(context, content)

    async def _fail_persistence(**_kwargs):
        raise RuntimeError("database unavailable")

    steps.model_turn_script = _candidate_turn
    monkeypatch.setattr(agent_module.ExecutionService, "record_agent_text_segment", _fail_persistence)

    events: list[Event] = []
    with pytest.raises(RuntimeError, match="database unavailable"):
        async for event in agent._run_turn_loop(context=context, run_state=run_state):
            events.append(event)

    assert not any(event.type == EventType.DELTA for event in events)


@pytest.mark.asyncio
async def test_structured_pre_tool_prose_stays_internal(monkeypatch, turn_steps):
    response_format = strict_json_schema("workflow_response", properties={"answer": {"type": "string"}})
    agent = Agent(name="StructuredAgent", max_turns=2, llm_config={"model": "openai/gpt-5.4"}, turn_steps=turn_steps)
    context = _context()
    run_state = _run_state(max_turns=2, response_format=response_format)
    dispatched_content: list[str] = []

    async def _tool_turn(request):  # noqa: ANN001, ANN202
        context = request.context
        content = "Great question, let me look into that."
        yield (
            Event.delta(
                call_id=context.call_id,
                content=content,
                root_call_id=context.root_call_id,
                seq=context.next_seq(),
            ),
            None,
        )
        yield (
            None,
            _chat_turn_result(
                context,
                content,
                tool_calls=[
                    {
                        "id": "call_lookup",
                        "type": "function",
                        "function": {"name": "lookup", "arguments": "{}"},
                    }
                ],
            ),
        )

    async def _execute_tool_calls(**kwargs):
        dispatched_content.append(kwargs["content"])
        if False:
            yield None

    run_state.executor = SimpleNamespace(execute=_execute_tool_calls)
    turn_steps.model_turn_script = _tool_turn

    events: list[Event] = []
    outcomes: list[TurnOutcome] = []
    async for event, outcome in agent._run_turn(
        context=context,
        run_state=run_state,
        conversation_part_ids_appended_as_continuations=set(),
    ):
        if event is not None:
            events.append(event)
        if outcome is not None:
            outcomes.append(outcome)

    assert outcomes == [TurnOutcome.CONTINUE]
    assert not any(event.type == EventType.DELTA for event in events)
    assert turn_steps.final_records == []
    assert dispatched_content == ["Great question, let me look into that."]


@pytest.mark.asyncio
async def test_structured_forced_final_fails_closed_without_streaming_invalid_content(monkeypatch, turn_steps):
    response_format = strict_json_schema("workflow_response", properties={"answer": {"type": "string"}})
    agent = Agent(name="StructuredAgent", max_turns=1, llm_config={"model": "openai/gpt-5.4"}, turn_steps=turn_steps)
    context = _context()
    run_state = _run_state(max_turns=1, response_format=response_format)
    calls: list[tuple[bool, str | dict | None]] = []

    async def _invalid_turn(request):  # noqa: ANN001, ANN202
        context = request.context
        durable_stream = request.durable_stream
        params = request.params
        content = '{"answer":3}'
        calls.append((durable_stream, params.tool_choice))
        yield (
            Event.delta(
                call_id=context.call_id,
                content=content,
                root_call_id=context.root_call_id,
                seq=context.next_seq(),
            ),
            None,
        )
        yield None, _chat_turn_result(context, content)

    turn_steps.model_turn_script = _invalid_turn

    events = [event async for event in agent._run_forced_final_turn(context=context, run_state=run_state)]

    assert not any(event.type == EventType.DELTA for event in events)
    [error] = [event for event in events if event.type == EventType.ERROR]
    assert error.content["error_type"] == "ResponseFormatValidationError"
    assert turn_steps.final_records == []
    assert calls == [(False, "none")] * 3
    assert all(message.get("role") != MessageRole.SYSTEM for message in context.conversation_history)


@pytest.mark.asyncio
async def test_structured_forced_final_publishes_during_persist_phase(monkeypatch, turn_steps):
    response_format = strict_json_schema("workflow_response", properties={"answer": {"type": "string"}})
    agent = Agent(name="StructuredAgent", max_turns=1, llm_config={"model": "openai/gpt-5.4"}, turn_steps=turn_steps)
    context = _context()
    run_state = _run_state(max_turns=1, response_format=response_format)

    async def _valid_turn(request):  # noqa: ANN001, ANN202
        context = request.context
        content = '{"answer":"done"}'
        yield None, _chat_turn_result(context, content)

    turn_steps.model_turn_script = _valid_turn

    events = [event async for event in agent._run_forced_final_turn(context=context, run_state=run_state)]

    publish_index = next(
        index
        for index, event in enumerate(events)
        if event.type == EventType.DELTA and event.content == '{"answer":"done"}'
    )
    persist_start_index = next(
        index
        for index, event in enumerate(events)
        if event.type == EventType.START and event.content.get("name") == "persist_forced_final_response"
    )
    persist_end_index = next(
        index
        for index, event in enumerate(events)
        if event.type == EventType.END
        and event.metadata.additional_data.get("phase_name") == "persist_forced_final_response"
    )
    assert persist_start_index < publish_index < persist_end_index
    assert turn_steps.final_records == [("final_no_tools", '{"answer":"done"}')]


class _EmptyThenTextLLM:
    def __init__(self) -> None:
        self.response_metadata_inputs: list[dict] = []

    async def create_response(self, **kwargs):  # noqa: ANN003
        response_metadata = kwargs["response_metadata"]
        self.response_metadata_inputs.append(dict(response_metadata))
        if len(self.response_metadata_inputs) == 1:
            response_metadata["response_id"] = "resp_empty"

            async def _empty_stream():
                yield SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            delta=SimpleNamespace(content=None, tool_calls=None, reasoning_content=None),
                            finish_reason="stop",
                        )
                    ]
                )

            return _empty_stream()

        response_metadata["response_id"] = "resp_ok"

        async def _text_stream():
            yield SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(content="Recovered answer.", tool_calls=None, reasoning_content=None),
                        finish_reason=None,
                    )
                ]
            )
            yield SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(content=None, tool_calls=None, reasoning_content=None),
                        finish_reason="stop",
                    )
                ]
            )

        return _text_stream()


class _FailingStreamLLM:
    async def create_response(self, **kwargs):  # noqa: ANN003
        response_metadata = kwargs["response_metadata"]
        response_metadata["_trace_diagnostics"] = {
            "stream_model_response": {
                "fields": {
                    "responses_terminal_event": "error",
                    "responses_visible_output_empty": True,
                },
                "spans": [],
            }
        }

        async def _stream():
            raise RuntimeError("provider stream exploded")
            yield  # pragma: no cover

        return _stream()


def _stream_idle_timeout() -> StreamIdleTimeout:
    return StreamIdleTimeout("openai/gpt-5.4-mini", 60, "idle")


def _authentication_error() -> Exception:
    return litellm.exceptions.AuthenticationError("bad api key", model="openai/gpt-5.4-mini", llm_provider="openai")


def _stream_from_steps(steps):
    async def _stream():
        for step in steps:
            if isinstance(step, BaseException):
                raise step
            yield step

    return _stream()


class _ScriptedStreamLLM:
    def __init__(self, attempts):
        self._attempts = list(attempts)
        self.response_metadata_inputs: list[dict] = []
        self.calls = 0

    async def create_response(self, **kwargs):  # noqa: ANN003
        if self.calls >= len(self._attempts):
            raise AssertionError("unexpected extra LLM stream attempt")
        self.response_metadata_inputs.append(dict(kwargs["response_metadata"]))
        steps = self._attempts[self.calls]()
        self.calls += 1
        return _stream_from_steps(steps)


def _patch_prepared_run(monkeypatch, agent: Agent, *, max_turns: int) -> _RunState:
    run_state = _run_state(max_turns=max_turns)

    async def _prepare_run(**kwargs):  # noqa: ANN003
        context = kwargs["context"]
        context.conversation_history.append({"role": MessageRole.USER, "content": kwargs["input"]})
        return run_state

    monkeypatch.setattr(agent, "_prepare_run", _prepare_run)
    return run_state


def _close_agent_background_tasks(monkeypatch) -> None:
    def _close(coro, **_kwargs):  # noqa: ANN001
        return asyncio.create_task(coro)

    for module in ("agent", "agent_run", "model_stream", "turn_response"):
        monkeypatch.setattr(f"agentflow_core.agents.{module}.fire_and_forget", _close)


@pytest.mark.asyncio
async def test_do_emits_pre_turn_trace_events(monkeypatch):
    agent = Agent(
        name="TracePersistenceAgent",
        llm_service=SimpleNamespace(),
        max_turns=0,
        llm_config={"model": "openai/gpt-5.4"},
    )
    context = _context(persist_trace_phases=True)
    phase = TracePhase.start(context, "prepare_request_context", "Prepare request context")
    trace_events = [phase.start_event(), phase.end_event(context, result={"ready": True})]
    run_state = _run_state(max_turns=0)
    run_state.trace_events = trace_events

    async def _prepare_run(**_kwargs):  # noqa: ANN003
        return run_state

    monkeypatch.setattr(agent, "_prepare_run", _prepare_run)

    events = [event async for event in agent._do("summarize tasks", context, max_turns=0)]

    # Both pre-turn phase events are still yielded into the stream unchanged;
    # the close phase is emitted after the run body completes.
    assert events[:2] == trace_events
    close_phase_ends = [
        event
        for event in events
        if event.type == EventType.END
        and event.metadata is not None
        and event.metadata.additional_data.get("phase_name") == "close_llmobs_span"
    ]
    assert len(close_phase_ends) == 1


@pytest.mark.asyncio
async def test_do_emits_prepare_failure_trace_events(monkeypatch):
    agent = Agent(
        name="TraceFailureAgent",
        llm_service=SimpleNamespace(),
        max_turns=0,
        llm_config={"model": "openai/gpt-5.4"},
    )
    context = _context(persist_trace_phases=True)

    async def prepare_request_context(_request_context, _context):  # noqa: ANN001
        raise RuntimeError("request context failed")

    monkeypatch.setattr(agent, "prepare_request_context", prepare_request_context)

    events = []
    with pytest.raises(RuntimeError, match="request context failed"):
        async for event in agent._do("summarize tasks", context, max_turns=0):
            events.append(event)

    assert [event.type for event in events] == [EventType.START, EventType.END]
    assert all(is_trace_phase_event(event) for event in events)
    assert events[1].content["success"] is False
    assert events[1].content["error_type"] == "RuntimeError"


@pytest.fixture
def turn_steps() -> ScriptedTurnSteps:
    """Turn steps that record each final answer instead of writing it to the transcript."""
    return ScriptedTurnSteps()


_LOOKUP_TOOL = {"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}


@pytest.mark.asyncio
async def test_turn_budget_note_rides_only_the_closing_tool_requests_and_is_removed(monkeypatch, turn_steps):
    class _ToolCallingUntilForcedFinalLLM:
        def __init__(self):
            self.calls: list[dict] = []

        async def create_response(self, **kwargs):  # noqa: ANN003
            self.calls.append(kwargs)
            call_number = len(self.calls)

            async def _stream():
                if call_number <= 4:
                    yield _stream_chunk(delta_tool_calls=[_tool_call_delta("lookup", call_id=f"c{call_number}")])
                    yield _stream_chunk(finish_reason="tool_calls")
                    return
                yield _stream_chunk(content="Done.")
                yield _stream_chunk(finish_reason="stop")

            return _stream()

    llm = _ToolCallingUntilForcedFinalLLM()
    agent = Agent(
        name="ResilientAgent",
        llm_service=llm,
        max_turns=4,
        llm_config={"model": "openai/gpt-5.4"},
        turn_steps=turn_steps,
    )
    context = _context()
    context.conversation_history.append({"role": MessageRole.USER, "content": "Do several tool-backed checks."})
    run_state = _run_state(max_turns=4)
    run_state.tools = [_LOOKUP_TOOL]

    async def _noop_dispatch(request):  # noqa: ANN001, ANN202
        if False:
            yield None

    turn_steps.tool_calls_script = _noop_dispatch

    _events = [event async for event in agent._run_turn_loop(context=context, run_state=run_state)]

    def _budget_notes(history: list[dict]) -> list[str]:
        return [
            message["content"]
            for message in history
            if message.get("role") == MessageRole.SYSTEM and str(message.get("content", "")).startswith("Turn budget:")
        ]

    sent_messages = [call["messages"] for call in llm.calls]
    assert len(sent_messages) == 5
    first, second, third, fourth, forced_final = (_budget_notes(messages) for messages in sent_messages)
    assert first == second == forced_final == []
    assert not _sends_a_window_no_root_rebuild_reproduces(sent_messages[0], history_windowed=False)
    assert len(third) == 1 and third[0].startswith("Turn budget: 2 of 4 tool-calling turns remain for this request.")
    assert len(fourth) == 1 and fourth[0].startswith("Turn budget: 1 of 4 tool-calling turns remain for this request.")
    assert sent_messages[2][-1]["content"] == third[0]
    assert _budget_notes(context.conversation_history) == []
    assert run_state.turn_state.completed is True
    assert run_state.turn_state.turn == 4


def test_a_run_limit_that_differs_from_the_stated_limit_is_restated_once_and_on_every_closing_note():
    budget = TurnBudget(base_max_turns=6)

    def note(turn: int, stated: int) -> str | None:
        built = build_turn_budget_note(budget, turn=turn, tools_offered=True, stated_max_turns=stated)
        return None if built is None else built["content"]

    assert note(1, 4) is None
    assert note(2, 4) == (
        "Turn budget: 5 of 6 tool-calling turns remain for this request. The limit for this request is 6, "
        "not the 4 stated in the system prompt. It is a ceiling, not a target; use what the task needs."
    )
    assert note(3, 4) is None
    assert note(5, 4).startswith(
        "Turn budget: 2 of 6 tool-calling turns remain for this request. The limit for this request is 6, "
        "not the 4 stated in the system prompt. Prioritize"
    )
    assert note(2, 0).startswith(
        "Turn budget: 5 of 6 tool-calling turns remain for this request. The limit for this request is 6. It"
    )
    assert note(2, 6) is None


def test_turn_budget_note_is_not_sent_on_a_request_that_offers_no_tools():
    context = _context()
    run_state = _run_state(max_turns=3)
    run_state.tools = [_LOOKUP_TOOL]
    run_state.turn_state.turn = 3

    assert append_turn_budget_note(context, run_state, LLMCallOverrides(tool_choice="none"), 3) is None
    run_state.tools = []
    assert append_turn_budget_note(context, run_state, LLMCallOverrides(), 3) is None
    assert context.conversation_history == []


def test_turn_budget_note_cleanup_removes_copied_transient_message():
    context = _context()
    run_state = _run_state(max_turns=3)
    run_state.tools = [_LOOKUP_TOOL]
    run_state.turn_state.turn = 2
    note = append_turn_budget_note(context, run_state, run_state.params, 3)
    assert note is not None
    context.conversation_history[-1] = dict(note)

    remove_turn_budget_note(context=context, note=note)

    assert context.conversation_history == []


@pytest.mark.asyncio
async def test_max_turns_zero_does_not_run_forced_final_turn(monkeypatch):
    steps = ScriptedTurnSteps(write_transcripts=True)
    agent = Agent(name="ResilientAgent", max_turns=0, llm_config={"model": "openai/gpt-5.4"}, turn_steps=steps)
    context = _context()
    run_state = _run_state(max_turns=0)

    events = [event async for event in agent._run_turn_loop(context=context, run_state=run_state)]

    assert [event for event in events if not is_trace_phase_event(event)] == []
    # max_turns=0 must not make an LLM call, forced wrap-up included.
    assert steps.model_requests == []
    assert run_state.turn_state.turn == 0
    assert run_state.turn_state.completed is False


@pytest.mark.asyncio
async def test_max_turns_zero_skips_memory_and_turn_loop(monkeypatch):
    agent = Agent(
        name="ResilientAgent",
        llm_service=SimpleNamespace(),
        max_turns=3,
        llm_config={"model": "openai/gpt-5.4"},
    )
    context = ExecutionContext(
        call_id="root_call_1",
        root_call_id="root_call_1",
        conversation_history=[
            {"role": MessageRole.USER, "content": "Earlier request", SEQ_KEY: 1},
            {"role": MessageRole.ASSISTANT, "content": "Earlier answer", SEQ_KEY: 2},
        ],
    )

    async def _unexpected_memory_management(*_args, **_kwargs):
        raise AssertionError("max_turns=0 must not run memory summarization")

    async def _unexpected_turn_loop(**_kwargs):
        raise AssertionError("max_turns=0 must not run the turn loop")
        yield None

    def _close_background_coro(coro, **_kwargs):
        coro.close()

    agent.memory_manager.compact_history = _unexpected_memory_management
    monkeypatch.setattr(agent, "_run_turn_loop", _unexpected_turn_loop)
    for module in ("agent", "agent_run", "model_stream", "turn_response"):
        monkeypatch.setattr(f"agentflow_core.agents.{module}.fire_and_forget", _close_background_coro)

    events = [event async for event in agent._do("do the work", context, max_turns=0)]

    assert [event for event in events if not is_trace_phase_event(event)] == []
    # Fresh user turn appended with no DB seq yet → no ``_seq`` key. It always
    # carries a send time: the ``<sent_at/>`` anchor is now the only way time
    # reaches the model, so every run stamps its newest message.
    appended = context.conversation_history[-1]
    assert {key: value for key, value in appended.items() if key != USER_TURN_STARTED_AT_KEY} == {
        "role": MessageRole.USER,
        "content": "do the work",
    }
    assert isinstance(appended[USER_TURN_STARTED_AT_KEY], datetime)
    assert SEQ_KEY not in appended
    assert [message_seq(m) for m in context.conversation_history] == [1, 2, None]


@pytest.mark.asyncio
async def test_negative_max_turns_is_rejected_before_history_mutation(monkeypatch):
    agent = Agent(
        name="ResilientAgent",
        llm_service=SimpleNamespace(),
        max_turns=3,
        llm_config={"model": "openai/gpt-5.4"},
    )
    context = _context()

    async def _unexpected_memory_management(*_args, **_kwargs):
        raise AssertionError("invalid max_turns must fail before memory management")

    agent.memory_manager.compact_history = _unexpected_memory_management
    original_history = list(context.conversation_history)

    with pytest.raises(ValueError, match="max_turns must be greater than or equal to 0"):
        async for _event in agent._do("do the work", context, max_turns=-1):
            pass

    assert context.conversation_history == original_history


@pytest.mark.asyncio
async def test_empty_response_retry_does_not_chain_unusable_response(turn_steps):
    llm = _EmptyThenTextLLM()
    agent = Agent(
        name="ResilientAgent",
        llm_service=llm,
        max_turns=2,
        llm_config={"model": "openai/gpt-5.4"},
        turn_steps=turn_steps,
    )
    context = _context()
    context.conversation_history.append({"role": MessageRole.USER, "content": "do the work"})
    run_state = _run_state(max_turns=2)

    events = [event async for event in agent._run_turn_loop(context=context, run_state=run_state)]

    assert any(event.type == EventType.DELTA and event.content == "Recovered answer." for event in events)
    assert turn_steps.final_records == [("final", "Recovered answer.")]
    assert len(llm.response_metadata_inputs) == 2
    assert "previous_response_id" not in llm.response_metadata_inputs[0]
    assert "previous_response_id" not in llm.response_metadata_inputs[1]


@pytest.mark.asyncio
async def test_empty_model_response_returns_prepare_stream_diagnostics():
    """An empty provider response still returns its bounded stream diagnostics."""
    llm = _EmptyThenTextLLM()
    agent = Agent(
        name="ResilientAgent",
        llm_service=llm,
        max_turns=2,
        llm_config={"model": "openai/gpt-5.4"},
    )
    context = _context()
    context.conversation_history.append({"role": MessageRole.USER, "content": "do the work"})
    run_state = _run_state(max_turns=2)

    items = [
        item
        async for item in agent._process_chat_turn(
            context,
            durable_stream=True,
            params=run_state.params,
            request_context=run_state.request_context,
            system_messages=run_state.system_messages,
            tools=run_state.tools,
            injection_invariants=run_state.injection_invariants,
            allowed_artifact_types=run_state.allowed_artifact_types,
            resolved_tenant_model=run_state.resolved_tenant_model,
        )
    ]

    payload = items[-1][1]
    assert payload is not None
    assert payload.stream_diagnostics is not None
    assert turn_diagnostics._PREPARE_MODEL_STREAM_DIAGNOSTIC in payload.stream_diagnostics


@pytest.mark.asyncio
async def test_provider_stream_failure_ends_stream_trace_phase():
    agent = Agent(
        name="ResilientAgent",
        llm_service=_FailingStreamLLM(),
        max_turns=1,
        llm_config={"model": "openai/gpt-5.4"},
    )
    context = _context()
    context.conversation_history.append({"role": MessageRole.USER, "content": "do the work"})
    run_state = _run_state(max_turns=1)

    events = []
    with pytest.raises(RuntimeError, match="provider stream exploded"):
        async for event, _result in agent._process_chat_turn(
            context,
            durable_stream=True,
            params=run_state.params,
            request_context=run_state.request_context,
            system_messages=run_state.system_messages,
            tools=run_state.tools,
            injection_invariants=run_state.injection_invariants,
            allowed_artifact_types=run_state.allowed_artifact_types,
            resolved_tenant_model=run_state.resolved_tenant_model,
        ):
            if event is not None:
                events.append(event)

    stream_end = [
        event for event in events if event.type == EventType.END and event.call_id.endswith(":stream_model_response")
    ]
    assert stream_end, "stream_model_response must end even when the provider stream raises"
    assert stream_end[-1].content["success"] is False
    assert stream_end[-1].content["error_type"] == "RuntimeError"
    assert stream_end[-1].content["result"]["responses_terminal_event"] == "error"
    assert stream_end[-1].content["result"]["responses_visible_output_empty"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("rate_limited", [False, True])
async def test_visible_content_stream_timeout_does_not_retry_and_marks_failed_partial(monkeypatch, rate_limited):
    _close_agent_background_tasks(monkeypatch)
    checkpoints: list[dict] = []

    async def _enqueue_outbox_and_apply(*_args, **_kwargs):
        return None

    async def _checkpoint_assistant_message_state(**kwargs):
        checkpoints.append(kwargs)
        return SimpleNamespace()

    async def _log_execution_metrics(**_kwargs) -> None:
        return None

    monkeypatch.setattr("agentflow_core.agents.agent.enqueue_outbox_and_apply", _enqueue_outbox_and_apply)
    monkeypatch.setattr(
        "agentflow_core.agents.agent.ExecutionService.checkpoint_assistant_message_state",
        _checkpoint_assistant_message_state,
    )
    monkeypatch.setattr(
        "agentflow_core.execution.recording.ExecutionService.log_execution_metrics",
        _log_execution_metrics,
    )
    llm = _ScriptedStreamLLM(
        [
            lambda: [
                _stream_chunk(content="Partial answer."),
                ProviderRateLimitError("cooldown", retry_after=0.01) if rate_limited else _stream_idle_timeout(),
            ],
            lambda: [
                _stream_chunk(content="Should not run."),
                _stream_chunk(finish_reason="stop"),
            ],
        ]
    )
    agent = Agent(
        name="ResilientAgent",
        llm_service=llm,
        max_turns=2,
        llm_config={"model": "openai/gpt-5.4"},
    )
    _patch_prepared_run(monkeypatch, agent, max_turns=2)

    with nonpersistent_agent_admission():
        events = [
            event
            async for event in agent.run(
                "do the work",
                stream=True,
                verbose=True,
                call_id="visible_timeout",
                conversation_id="conv_visible_timeout",
            )
        ]

    terminal_errors = [event for event in events if event.type == EventType.ERROR]
    failed_partial_checkpoints = [
        checkpoint for checkpoint in checkpoints if checkpoint.get("stream_state") == "failed_partial"
    ]

    assert llm.calls == 1
    assert any(event.type == EventType.DELTA and event.content == "Partial answer." for event in events)
    assert terminal_errors[-1].content["error_type"] == (
        "ProviderRateLimitError" if rate_limited else "StreamIdleTimeout"
    )
    assert failed_partial_checkpoints
    assert failed_partial_checkpoints[-1]["content"] == "Partial answer."
    assert failed_partial_checkpoints[-1]["error_info"]["error_type"] == (
        "ProviderRateLimitError" if rate_limited else "StreamIdleTimeout"
    )


@pytest.mark.asyncio
async def test_authentication_error_mid_stream_does_not_retry(monkeypatch):
    _close_agent_background_tasks(monkeypatch)
    llm = _ScriptedStreamLLM(
        [
            lambda: [_authentication_error()],
            lambda: [
                _stream_chunk(content="Should not run."),
                _stream_chunk(finish_reason="stop"),
            ],
        ]
    )
    agent = Agent(
        name="ResilientAgent",
        llm_service=llm,
        max_turns=2,
        llm_config={"model": "openai/gpt-5.4"},
    )
    _patch_prepared_run(monkeypatch, agent, max_turns=2)

    events = [
        event
        async for event in agent.run(
            "do the work",
            stream=True,
            verbose=True,
            call_id="auth_no_retry",
        )
    ]

    terminal_errors = [event for event in events if event.type == EventType.ERROR]

    assert llm.calls == 1
    assert terminal_errors[-1].content["error_type"] == "AuthenticationError"


@pytest.mark.asyncio
async def test_max_turns_prior_answer_survives_an_empty_wrap_up(monkeypatch, turn_steps):
    """A prior answer survives an empty wrap-up."""
    agent = Agent(name="ResilientAgent", max_turns=1, llm_config={"model": "openai/gpt-5.4"}, turn_steps=turn_steps)
    context = _context()
    run_state = _run_state(max_turns=1)
    supersede = AsyncMock()
    monkeypatch.setattr(agent_module.ExecutionService, "supersede_assistant_message_state", supersede)

    async def _tool_then_empty(request):  # noqa: ANN001, ANN202
        context = request.context
        params = request.params
        # Turn 1: request a tool (consumes the only turn). Forced-final
        # turns (tool_choice == "none") come back empty no matter how often retried.
        if params is not None and params.tool_choice == "none":
            yield (
                None,
                ChatTurnResult(
                    content="",
                    tool_calls=[],
                    reasoning="",
                    content_start_seq=context.next_seq(),
                    reasoning_start_seq=None,
                ),
            )
            return
        yield (
            None,
            ChatTurnResult(
                content="Let me look up those pipeline accounts.",
                tool_calls=[{"id": "c1", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}],
                reasoning="",
                content_start_seq=context.next_seq(),
                reasoning_start_seq=None,
            ),
        )

    async def _empty_executor(*_args, **_kwargs):
        if False:
            yield None

    run_state.executor = SimpleNamespace(execute=_empty_executor)
    monkeypatch.setattr(
        Agent,
        "memory_manager",
        property(lambda _self: SimpleNamespace(config=SimpleNamespace(compaction_threshold_pct=100.0))),
    )
    turn_steps.model_turn_script = _tool_then_empty

    events = [event async for event in agent._run_turn_loop(context=context, run_state=run_state)]

    error_events = [event for event in events if event.type == EventType.ERROR]
    assert len(error_events) == 1
    assert error_events[0].content["error_type"] == "MaxTurnsExhaustedError"
    assert error_events[0].metadata.additional_data["terminal_outcome"] == "incomplete"
    assert turn_steps.final_records == []
    assert run_state.turn_state.completed is False


@pytest.mark.asyncio
async def test_forced_final_steers_and_retries_then_succeeds(monkeypatch, turn_steps):
    """C4: the forced wrap-up turn is steered with a system instruction and
    retried on empty; a non-empty retry produces the final answer. The
    wrap-up keeps the run's tools attached while tool_choice="none" forbids
    further calls."""
    lookup_tool_definition = {
        "type": "function",
        "function": {"name": "lookup", "description": "Look things up", "parameters": {"type": "object"}},
    }
    agent = Agent(name="ResilientAgent", max_turns=1, llm_config={"model": "openai/gpt-5.4"}, turn_steps=turn_steps)
    context = _context()
    run_state = _run_state(max_turns=1)
    run_state.tools = [lookup_tool_definition]
    run_state.system_messages = [
        {"role": MessageRole.SYSTEM, "content": "Stay in the ResilientAgent voice and tenant format."}
    ]

    seen_system_messages: list[str] = []
    forced_system_kwargs: list[list[dict[str, str]]] = []
    forced_calls = {"n": 0}
    forced_tools: list = []

    async def _process(request):  # noqa: ANN001, ANN202
        context = request.context
        params = request.params
        tools = request.tools
        system_messages = request.system_messages
        if params is not None and params.tool_choice == "none":
            forced_tools.append(tools)
            forced_system_kwargs.append(system_messages)
            # Capture the temporary trailing steering instruction visible only during the wrap-up call.
            seen_system_messages.extend(
                m["content"] for m in context.conversation_history if m["role"] == MessageRole.SYSTEM
            )
            forced_calls["n"] += 1
            if forced_calls["n"] == 1:
                yield (
                    None,
                    ChatTurnResult(
                        content="",
                        tool_calls=[],
                        reasoning="",
                        content_start_seq=context.next_seq(),
                        reasoning_start_seq=None,
                    ),
                )
            else:
                yield (
                    None,
                    ChatTurnResult(
                        content="Here is the summary of what I found.",
                        tool_calls=[],
                        reasoning="",
                        content_start_seq=context.next_seq(),
                        reasoning_start_seq=None,
                    ),
                )
            return
        yield (
            None,
            ChatTurnResult(
                content="",
                tool_calls=[{"id": "c1", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}],
                reasoning="",
                content_start_seq=context.next_seq(),
                reasoning_start_seq=None,
            ),
        )

    async def _noop_dispatch(request):  # noqa: ANN001, ANN202
        if False:
            yield None

    turn_steps.model_turn_script = _process
    turn_steps.tool_calls_script = _noop_dispatch

    events = [event async for event in agent._run_turn_loop(context=context, run_state=run_state)]

    assert forced_calls["n"] == 2, "forced-final must retry once after an empty response"
    assert forced_tools == [[lookup_tool_definition], [lookup_tool_definition]], (
        "forced-final turns must keep the run's tools attached instead of stripping the tools param"
    )
    assert forced_system_kwargs == [run_state.system_messages, run_state.system_messages]
    assert "ResilientAgent voice" in forced_system_kwargs[0][0]["content"]
    final_prompt = seen_system_messages[0]
    assert "tool-calling budget is exhausted" in final_prompt
    assert "Do not attempt further tool calls" in final_prompt
    assert "Be explicit about completeness" in final_prompt
    assert "state what was finished and verified" in final_prompt
    assert "do not present partial results as a complete answer" in final_prompt
    assert "Use the most direct tool" not in final_prompt
    assert all(m.get("role") != MessageRole.SYSTEM for m in context.conversation_history), (
        "forced-final steering must not persist into conversation history"
    )
    progress_events = [
        e for e in events if e.type == EventType.REFINEMENT and e.content.get("status") == "retrying_empty_response"
    ]
    assert len(progress_events) == 1, "an empty-retry must surface a progress event before the backoff"
    assert turn_steps.final_records == [("final_no_tools", "Here is the summary of what I found.")]
    assert run_state.turn_state.completed is True


@pytest.mark.asyncio
async def test_forced_final_provider_request_preserves_system_prompt_after_tool_turn(monkeypatch, turn_steps):
    """A forced wrap-up after a tool turn preserves the cached run-wide system prompt."""
    lookup_tool_definition = {
        "type": "function",
        "function": {"name": "lookup", "description": "Look things up", "parameters": {"type": "object"}},
    }
    system_prompt = "You are ResilientAgent. Preserve the tenant house style."

    class _ToolThenForcedFinalLLM:
        def __init__(self):
            self.calls: list[dict] = []

        async def create_response(self, **kwargs):
            self.calls.append(kwargs)

            async def _stream():
                if kwargs["tool_choice"] == "none":
                    yield _stream_chunk(content="Here is the final summary.")
                    yield _stream_chunk(finish_reason="stop")
                    return

                yield _stream_chunk(delta_tool_calls=[_tool_call_delta("lookup")])
                yield _stream_chunk(finish_reason="tool_calls")

            return _stream()

    llm = _ToolThenForcedFinalLLM()
    agent = Agent(
        name="ResilientAgent",
        llm_service=llm,
        max_turns=1,
        llm_config={"model": "openai/gpt-5.4"},
        turn_steps=turn_steps,
    )
    context = _context()
    context.conversation_history.append({"role": MessageRole.USER, "content": "Look up the renewal risk."})
    run_state = _run_state(max_turns=1)
    run_state.tools = [lookup_tool_definition]
    run_state.request_context.system_prompt_override = system_prompt
    run_state.system_messages = agent._build_system_messages(request_context=run_state.request_context)
    assert run_state.system_messages
    assert system_prompt in run_state.system_messages[0]["content"]

    async def _noop_dispatch(request):  # noqa: ANN001, ANN202
        if False:
            yield None

    turn_steps.tool_calls_script = _noop_dispatch

    events = [event async for event in agent._run_turn_loop(context=context, run_state=run_state)]

    assert any(event.type == EventType.DELTA for event in events)
    assert turn_steps.final_records == [("final_no_tools", "Here is the final summary.")]
    assert len(llm.calls) == 2
    forced_call = llm.calls[1]
    assert forced_call["tool_choice"] == "none"
    sent_messages = forced_call["messages"]
    assert sent_messages[0]["role"] == MessageRole.SYSTEM
    assert system_prompt in sent_messages[0]["content"]
    assert sent_messages[-1]["role"] == MessageRole.SYSTEM
    assert "tool-calling budget is exhausted" in sent_messages[-1]["content"]
    assert "Do not attempt further tool calls" in sent_messages[-1]["content"]
    assert "Be explicit about completeness" in sent_messages[-1]["content"]
    assert "state what was finished and verified" in sent_messages[-1]["content"]
    assert "do not present partial results as a complete answer" in sent_messages[-1]["content"]
    assert all(message.get("role") != MessageRole.SYSTEM for message in context.conversation_history), (
        "forced-final steering must not persist into conversation history"
    )


@pytest.mark.asyncio
async def test_forced_final_low_turn_partial_work_discloses_unfinished_part(monkeypatch, turn_steps):
    """A low max_turns wrap-up should surface partial completion instead of sounding all-done."""
    lookup_tool_definition = {
        "type": "function",
        "function": {"name": "lookup", "description": "Look things up", "parameters": {"type": "object"}},
    }
    final_answer = (
        "I finished parts 1 and 2 and verified their tool results. "
        "Part 3 was not completed; the concrete next step is to run the remaining lookup."
    )

    class _PartialWorkLLM:
        def __init__(self):
            self.calls: list[dict] = []

        async def create_response(self, **kwargs):
            self.calls.append(kwargs)

            async def _stream():
                if kwargs["tool_choice"] == "none":
                    steering = kwargs["messages"][-1]["content"]
                    assert "Be explicit about completeness" in steering
                    assert "state what was finished and verified" in steering
                    assert "do not present partial results as a complete answer" in steering
                    yield _stream_chunk(content=final_answer)
                    yield _stream_chunk(finish_reason="stop")
                    return

                yield _stream_chunk(delta_tool_calls=[_tool_call_delta("lookup")])
                yield _stream_chunk(finish_reason="tool_calls")

            return _stream()

    llm = _PartialWorkLLM()
    agent = Agent(
        name="ResilientAgent",
        llm_service=llm,
        max_turns=1,
        llm_config={"model": "openai/gpt-5.4"},
        turn_steps=turn_steps,
    )
    context = _context()
    context.conversation_history.append(
        {"role": MessageRole.USER, "content": "Do part 1, part 2, and part 3 before answering."}
    )
    run_state = _run_state(max_turns=1)
    run_state.tools = [lookup_tool_definition]

    async def _partial_dispatch(request):  # noqa: ANN001, ANN202
        context = request.context
        context.conversation_history.append(
            {
                "role": MessageRole.TOOL,
                "tool_call_id": "call_lookup",
                "name": "lookup",
                "content": "Part 1 complete. Part 2 complete. Part 3 has not run.",
            }
        )
        if False:
            yield None

    turn_steps.tool_calls_script = _partial_dispatch

    events = [event async for event in agent._run_turn_loop(context=context, run_state=run_state)]

    assert len(llm.calls) == 2
    assert llm.calls[-1]["tool_choice"] == "none"
    assert any(event.type == EventType.DELTA for event in events)
    assert turn_steps.final_records == [("final_no_tools", final_answer)]
    persisted_answer = turn_steps.final_records[0][1]
    assert "Part 3 was not completed" in persisted_answer
    assert "concrete next step" in persisted_answer
    assert run_state.turn_state.completed is True


@pytest.mark.asyncio
async def test_forced_final_request_uses_tool_choice_none_prompt_and_keeps_tool_history(turn_steps):
    """The wrap-up LLM call receives the run-wide prompt plus trailing no-tool steering.

    Completed tool calls/results remain in conversation history as evidence,
    and tools stay attached so that history remains valid while
    tool_choice="none" forbids new calls.
    """
    lookup_tool_definition = {
        "type": "function",
        "function": {"name": "lookup", "description": "Look things up", "parameters": {"type": "object"}},
    }

    class _CapturingLLM:
        def __init__(self):
            self.calls: list[dict] = []

        async def create_response(self, **kwargs):
            self.calls.append(kwargs)

            async def _stream():
                yield _stream_chunk(content="Here is the summary from the gathered information.")
                yield _stream_chunk(finish_reason="stop")

            return _stream()

    llm = _CapturingLLM()
    system_prompt = "You are ResilientAgent. Preserve the tenant house style."
    agent = Agent(
        name="ResilientAgent",
        llm_service=llm,
        max_turns=1,
        llm_config={"model": "openai/gpt-5.4"},
        turn_steps=turn_steps,
    )
    context = _context()
    context.conversation_history.extend(
        [
            {"role": MessageRole.USER, "content": "Look up the renewal risk."},
            {
                "role": MessageRole.ASSISTANT,
                "content": "",
                "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}],
            },
            {"role": MessageRole.TOOL, "tool_call_id": "c1", "name": "lookup", "content": "Renewal risk is high."},
        ]
    )
    run_state = _run_state(max_turns=1)
    run_state.tools = [lookup_tool_definition]
    run_state.request_context.system_prompt_override = system_prompt
    run_state.system_messages = agent._build_system_messages(request_context=run_state.request_context)
    assert run_state.system_messages
    assert system_prompt in run_state.system_messages[0]["content"]

    events = [event async for event in agent._run_forced_final_turn(context=context, run_state=run_state)]

    assert any(event.type == EventType.DELTA for event in events)
    assert turn_steps.final_records == [("final_no_tools", "Here is the summary from the gathered information.")]
    assert len(llm.calls) == 1
    call = llm.calls[0]
    assert call["tools"] == [lookup_tool_definition]
    assert call["tool_choice"] == "none"
    sent_messages = call["messages"]
    system_messages = [message for message in sent_messages if message.get("role") == MessageRole.SYSTEM]
    assert len(system_messages) == 3
    assert "<no_reply/>" in system_messages[1]["content"]
    assert sent_messages[0]["role"] == MessageRole.SYSTEM
    assert system_prompt in sent_messages[0]["content"]
    assert sent_messages[-1]["role"] == MessageRole.SYSTEM
    final_prompt = sent_messages[-1]["content"]
    assert "tool-calling budget is exhausted" in final_prompt
    assert "Do not attempt further tool calls" in final_prompt
    assert "Be explicit about completeness" in final_prompt
    assert "state what was finished and verified" in final_prompt
    assert "do not present partial results as a complete answer" in final_prompt
    assert "Use the most direct tool" not in final_prompt
    assert "Use tools proactively" not in final_prompt
    assert any(message.get("tool_calls") for message in sent_messages), "prior tool calls stay as history"
    assert any(message.get("role") == MessageRole.TOOL for message in sent_messages), (
        "prior tool results stay as history"
    )
    assert all(message.get("role") != MessageRole.SYSTEM for message in context.conversation_history), (
        "forced-final steering must not persist into conversation history"
    )


@pytest.mark.asyncio
async def test_forced_final_length_status_event_matches_event_iterator_contract():
    steps = ScriptedTurnSteps()
    agent = Agent(name="ResilientAgent", max_turns=1, llm_config={"model": "openai/gpt-5.4"}, turn_steps=steps)
    context = _context()
    run_state = _run_state(max_turns=1)

    async def _length_limited_turn(request):  # noqa: ANN001, ANN202
        yield (
            None,
            ChatTurnResult(
                content="Capped wrap-up.",
                tool_calls=[],
                reasoning="",
                content_start_seq=1,
                reasoning_start_seq=None,
                finish_reason="length",
            ),
        )

    steps.model_turn_script = _length_limited_turn

    events = [event async for event in agent._run_forced_final_turn(context=context, run_state=run_state)]

    assert all(hasattr(event, "type") for event in events)
    status_events = [
        event
        for event in events
        if event.type == EventType.REFINEMENT
        and isinstance(event.content, dict)
        and event.content.get("status") == "response_length_limit_reached"
    ]
    assert len(status_events) == 1
    status_index = events.index(status_events[0])
    persist_start_index = next(
        index
        for index, event in enumerate(events)
        if event.type == EventType.START
        and isinstance(event.content, dict)
        and event.content.get("name") == "persist_forced_final_response"
    )
    persist_end_index = next(
        index
        for index, event in enumerate(events)
        if event.type == EventType.END
        and event.metadata.additional_data.get("phase_name") == "persist_forced_final_response"
    )
    assert persist_start_index < status_index < persist_end_index
    [persisted] = steps.final_transcripts
    assert persisted.phase_text == "final_no_tools"
    assert persisted.turn_result.finish_reason == "length"
    assert context.get_custom_metrics()["llm_finish_reason_counts"] == {"length": 1}
    assert context.get_custom_metrics()["final_response_truncated"] is True


@pytest.mark.asyncio
async def test_forced_final_cleanup_removes_steering_prompt_on_error(monkeypatch):
    steps = ScriptedTurnSteps(write_transcripts=True)
    agent = Agent(name="ResilientAgent", max_turns=1, llm_config={"model": "openai/gpt-5.4"}, turn_steps=steps)
    context = ExecutionContext(
        call_id="root_call_1",
        root_call_id="root_call_1",
        conversation_history=[
            {"role": MessageRole.USER, "content": "Look up the renewal risk.", SEQ_KEY: 1},
            {"role": MessageRole.ASSISTANT, "content": "Working on it.", SEQ_KEY: 2},
        ],
    )
    run_state = _run_state(max_turns=1)

    async def _probe_then_raise(request):  # noqa: ANN001, ANN202
        context = request.context
        params = request.params
        assert params is not None and params.tool_choice == "none"
        forced_index = len(context.conversation_history) - 1
        # Temporary steering turn carries no ``_seq``.
        assert context.conversation_history[forced_index]["role"] == MessageRole.SYSTEM
        assert SEQ_KEY not in context.conversation_history[forced_index]
        raise RuntimeError("forced-final cleanup probe")
        yield None

    steps.model_turn_script = _probe_then_raise

    with pytest.raises(RuntimeError, match="forced-final cleanup probe"):
        _events = [event async for event in agent._run_forced_final_turn(context=context, run_state=run_state)]

    assert all(message.get("role") != MessageRole.SYSTEM for message in context.conversation_history)
    # Retained turns keep their stamped seqs.
    assert [message_seq(m) for m in context.conversation_history] == [1, 2]


@pytest.mark.asyncio
async def test_forced_final_cleanup_skips_when_prompt_was_already_removed(monkeypatch):
    steps = ScriptedTurnSteps(write_transcripts=True)
    agent = Agent(name="ResilientAgent", max_turns=1, llm_config={"model": "openai/gpt-5.4"}, turn_steps=steps)
    context = ExecutionContext(
        call_id="root_call_1",
        root_call_id="root_call_1",
        conversation_history=[
            {"role": MessageRole.USER, "content": "Look up the renewal risk.", SEQ_KEY: 1},
            {"role": MessageRole.ASSISTANT, "content": "Working on it.", SEQ_KEY: 2},
        ],
    )
    run_state = _run_state(max_turns=1)

    async def _remove_prompt_then_raise(request):  # noqa: ANN001, ANN202
        context = request.context
        params = request.params
        assert params is not None and params.tool_choice == "none"
        assert context.conversation_history[-1]["role"] == MessageRole.SYSTEM
        context.conversation_history.pop()
        raise RuntimeError("forced-final missing prompt cleanup probe")
        yield None

    steps.model_turn_script = _remove_prompt_then_raise

    with pytest.raises(RuntimeError, match="forced-final missing prompt cleanup probe"):
        _events = [event async for event in agent._run_forced_final_turn(context=context, run_state=run_state)]

    assert all(message.get("role") != MessageRole.SYSTEM for message in context.conversation_history)
    assert [message_seq(m) for m in context.conversation_history] == [1, 2]


@pytest.mark.asyncio
async def test_max_turns_with_no_prior_work_still_errors(monkeypatch, turn_steps):
    """C4: with genuinely nothing to fall back to, fail loud — the bare
    MaxTurnsExhaustedError is still emitted (no silent empty completion)."""
    agent = Agent(name="ResilientAgent", max_turns=1, llm_config={"model": "openai/gpt-5.4"}, turn_steps=turn_steps)
    context = _context()
    original_metadata = EventMetadata(display_name="Relay counter", icon="keyword-tag", additional_data={"marker": 7})
    context = dataclasses.replace(context, metadata=original_metadata)
    run_state = _run_state(max_turns=1)

    async def _always_empty(request):  # noqa: ANN001, ANN202
        context = request.context
        params = request.params
        if params is not None and params.tool_choice == "none":
            yield (
                None,
                ChatTurnResult(
                    content="",
                    tool_calls=[],
                    reasoning="",
                    content_start_seq=context.next_seq(),
                    reasoning_start_seq=None,
                ),
            )
            return
        yield (
            None,
            ChatTurnResult(
                content="",
                tool_calls=[{"id": "c1", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}],
                reasoning="",
                content_start_seq=context.next_seq(),
                reasoning_start_seq=None,
            ),
        )

    async def _noop_dispatch(request):  # noqa: ANN001, ANN202
        if False:
            yield None

    turn_steps.model_turn_script = _always_empty
    turn_steps.tool_calls_script = _noop_dispatch

    events = [event async for event in agent._run_turn_loop(context=context, run_state=run_state)]

    error_events = [e for e in events if e.type == EventType.ERROR]
    assert len(error_events) == 1
    assert error_events[0].content["error_type"] == "MaxTurnsExhaustedError"
    assert error_events[0].metadata.display_name == "Relay counter"
    assert error_events[0].metadata.icon == "keyword-tag"
    assert error_events[0].metadata.additional_data["marker"] == 7
    assert original_metadata.additional_data == {"marker": 7}
    assert turn_steps.final_records == []
    assert run_state.turn_state.completed is False


@pytest.mark.asyncio
async def test_empty_response_error_preserves_stream_diagnostics(monkeypatch):
    """Provider counters remain available when an empty turn reaches the terminal error."""
    agent = Agent(name="ResilientAgent", max_turns=1, llm_config={"model": "openai/gpt-5.4"})
    context = _context()
    run_state = _run_state(max_turns=1)
    diagnostics = {
        turn_diagnostics._PREPARE_MODEL_STREAM_DIAGNOSTIC: {"attempts": 1},
        "open_provider_stream": {"attempts": 1},
        "stream_model_response": {
            "provider_chunk_count": 1,
            "emitted_chunk_count": 1,
            "content_characters": 0,
            "reasoning_characters": 0,
            "tool_call_count": 0,
            "finish_reason": "stop",
        },
    }

    async def _always_empty(**_kwargs):
        yield (
            None,
            ChatTurnPayload(
                final_response="",
                tool_calls=[],
                reasoning_summary=None,
                thinking_blocks=None,
                reasoning_items=None,
                stream_diagnostics=diagnostics,
            ),
        )

    monkeypatch.setattr(agent, "chat", _always_empty)

    events = [event async for event in agent._run_turn_loop(context=context, run_state=run_state)]

    errors = [event for event in events if event.type == EventType.ERROR]
    assert len(errors) == 1
    assert errors[0].content["error_type"] == "LLMEmptyResponseError"
    history = errors[0].metadata.additional_data["llm_stream_diagnostics"]
    assert len(history) == 2
    assert all(item["stream_model_response"]["provider_chunk_count"] == 1 for item in history)


@pytest.mark.asyncio
async def test_transient_empty_response_does_not_consume_turn_budget(monkeypatch, turn_steps):
    """H13: a transient empty LLM response is retried without burning one of
    the user's max_turns, and surfaces a progress event before the backoff."""
    agent = Agent(name="ResilientAgent", max_turns=2, llm_config={"model": "openai/gpt-5.4"}, turn_steps=turn_steps)
    context = _context()
    run_state = _run_state(max_turns=2)

    scripted: list[ChatTurnResult] = [
        # Turn 1 attempt: empty (transient).
        ChatTurnResult(content="", tool_calls=[], reasoning="", content_start_seq=1, reasoning_start_seq=None),
        # Retry of turn 1: real content. Should NOT have cost a turn.
        ChatTurnResult(
            content="First substantive answer.",
            tool_calls=[],
            reasoning="",
            content_start_seq=2,
            reasoning_start_seq=None,
        ),
    ]

    async def _scripted(request):  # noqa: ANN001, ANN202
        yield None, scripted.pop(0)

    turn_steps.model_turn_script = _scripted

    events = [event async for event in agent._run_turn_loop(context=context, run_state=run_state)]

    progress_events = [
        e for e in events if e.type == EventType.REFINEMENT and e.content.get("status") == "retrying_empty_response"
    ]
    assert len(progress_events) == 1, "the empty retry must emit a progress event before sleeping"
    # The empty attempt was rolled back: only the productive turn counted, so
    # the run completed in turn 1 with a full turn still to spare.
    assert run_state.turn_state.turn == 1
    # The retry produced content, so the transient-empty counter resets to 0;
    # the cap bounds consecutive blips, not the run's lifetime total.
    assert run_state.turn_state.empty_response_retries == 0
    assert turn_steps.final_records == [("final", "First substantive answer.")]
    assert run_state.turn_state.completed is True


@pytest.mark.asyncio
async def test_empty_response_counter_resets_after_productive_turn(monkeypatch, turn_steps):
    """A long, healthy run that hits scattered empty blips between productive
    turns must not die: the counter resets on output, so the cap bounds
    *consecutive* empties rather than accumulating run-wide."""
    agent = Agent(name="ResilientAgent", max_turns=10, llm_config={"model": "openai/gpt-5.4"}, turn_steps=turn_steps)
    context = _context()
    run_state = _run_state(max_turns=10)

    def _tool_turn() -> ChatTurnResult:
        return ChatTurnResult(
            content="",
            tool_calls=[{"id": "c", "type": "function", "function": {"name": "noop", "arguments": "{}"}}],
            reasoning="",
            content_start_seq=1,
            reasoning_start_seq=None,
        )

    def _empty_turn() -> ChatTurnResult:
        return ChatTurnResult(content="", tool_calls=[], reasoning="", content_start_seq=1, reasoning_start_seq=None)

    def _final_turn() -> ChatTurnResult:
        return ChatTurnResult(
            content="Done.", tool_calls=[], reasoning="", content_start_seq=1, reasoning_start_seq=None
        )

    # One empty, a productive tool turn (resets), one more empty, another
    # productive turn (resets), then the final answer. Multiple lifetime
    # empties are fine; the cap bounds consecutive blank provider turns.
    scripted: list[ChatTurnResult] = [
        _empty_turn(),
        _tool_turn(),
        _empty_turn(),
        _tool_turn(),
        _final_turn(),
    ]

    async def _scripted(request):  # noqa: ANN001, ANN202
        yield None, scripted.pop(0)

    async def _noop_dispatch(request):  # noqa: ANN001, ANN202
        if False:
            yield None

    turn_steps.model_turn_script = _scripted
    turn_steps.tool_calls_script = _noop_dispatch

    events = [event async for event in agent._run_turn_loop(context=context, run_state=run_state)]

    # The run reached the final answer instead of erroring on a lifetime cap.
    assert turn_steps.final_records == [("final", "Done.")]
    assert run_state.turn_state.completed is True
    assert run_state.turn_state.empty_response_retries == 0
    # All scripted turns were consumed.
    assert scripted == []
    assert any(e.type == EventType.REFINEMENT and e.content.get("status") == "retrying_empty_response" for e in events)


@pytest.mark.asyncio
async def test_dispatch_tool_calls_passes_runtime_and_model_reserve(monkeypatch):
    """Dispatch preserves the caller's model reserve, runtime context, and tool catalog."""
    agent = Agent(
        name="ResilientAgent",
        max_turns=3,
        llm_config={"model": "openai/gpt-5.4-mini", "temperature": 0.0, "max_tokens": 4321},
    )
    context = _context()
    run_state = _run_state(max_turns=3)
    run_state.injection_invariants.persisted_context_blocks.append("<distinctive>RUNTIME_CONTEXT</distinctive>")
    executor_kwargs: dict[str, Any] = {}

    async def _empty_executor(*_args, **kwargs):
        executor_kwargs.update(kwargs)
        if False:
            yield None

    run_state.executor = SimpleNamespace(execute=_empty_executor)
    # Neutralize the post-tool compaction check so the real
    # ``_dispatch_tool_calls`` body runs without standing up the LLM service
    # the ``memory_manager`` cached_property would otherwise construct.
    monkeypatch.setattr(
        Agent,
        "memory_manager",
        property(lambda _self: SimpleNamespace(config=SimpleNamespace(compaction_threshold_pct=100.0))),
    )

    pretool_seq = context.next_seq()
    turn_result = ChatTurnResult(
        content="Working on it — pulled the account list, checking ownership next.",
        tool_calls=[{"id": "c1", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}],
        reasoning="",
        content_start_seq=pretool_seq,
        reasoning_start_seq=None,
    )

    # Exercise real dispatch without database writes.
    async for _event in agent._dispatch_tool_calls(
        context=context,
        run_state=run_state,
        turn_result=turn_result,
        buffered_events=[],
    ):
        pass

    assert executor_kwargs["system_messages"] is run_state.system_messages
    assert executor_kwargs["tools"] is run_state.tools
    assert "<distinctive>RUNTIME_CONTEXT</distinctive>" in str(executor_kwargs["runtime_context_messages"])
    assert executor_kwargs["response_reserve_tokens"] == 4321


@pytest.mark.asyncio
async def test_dispatch_tool_calls_emits_trace_phase(monkeypatch):
    agent = Agent(name="TraceDispatchAgent", max_turns=3, llm_config={"model": "openai/gpt-5.4"}, turn_steps=turn_steps)
    context = _context()
    run_state = _run_state(max_turns=3)

    async def _empty_executor(*_args, **_kwargs):
        if False:
            yield None

    run_state.executor = SimpleNamespace(execute=_empty_executor)
    monkeypatch.setattr(
        Agent,
        "memory_manager",
        property(lambda _self: SimpleNamespace(config=SimpleNamespace(compaction_threshold_pct=100.0))),
    )

    turn_result = ChatTurnResult(
        content="",
        tool_calls=[{"id": "c1", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}],
        reasoning="",
        content_start_seq=context.next_seq(),
        reasoning_start_seq=None,
    )

    events = [
        event
        async for event in agent._dispatch_tool_calls(
            context=context,
            run_state=run_state,
            turn_result=turn_result,
            buffered_events=[],
        )
    ]
    phase_events = [event for event in events if is_trace_phase_event(event)]

    assert [event.type for event in phase_events] == [EventType.START, EventType.END]
    assert phase_events[0].content == {
        "name": "dispatch_tool_calls",
        "role": "phase",
        "input": {"tool_call_count": 1, "tool_names": ["lookup"]},
    }
    assert phase_events[0].parent_call_id == context.call_id
    assert phase_events[1].content["success"] is True
    assert phase_events[1].content["result"] == {"tool_call_count": 1, "forwarded_event_count": 0}


@pytest.mark.parametrize(
    ("invocation_mode", "expected_phrase", "forbidden_phrase"),
    [
        (AgentInvocationMode.DIRECT, "Deliver your answer to the user now", "reply to the parent agent"),
        (AgentInvocationMode.DELEGATED, "Deliver your reply to the parent agent now", "answer to the user"),
    ],
    ids=["direct", "delegated"],
)
@pytest.mark.asyncio
async def test_forced_final_steering_text_matches_invocation_mode(
    monkeypatch,
    turn_steps,
    invocation_mode,
    expected_phrase,
    forbidden_phrase,
):
    agent = Agent(name="SteeringAgent", max_turns=1, llm_config={"model": "openai/gpt-5.4"}, turn_steps=turn_steps)
    context = _context()
    run_state = _run_state(max_turns=1)
    run_state.request_context = RuntimeContext(
        memory_enabled=True, agent_invocation_mode=invocation_mode, memory_policy=MemoryPolicy()
    )
    steering_contents: list[str] = []

    async def _final_turn(request):  # noqa: ANN001, ANN202
        context = request.context
        steering_contents.extend(
            message["content"] for message in context.conversation_history if message.get("role") == MessageRole.SYSTEM
        )
        yield None, _chat_turn_result(context, "wrapped up")

    turn_steps.model_turn_script = _final_turn

    events = [event async for event in agent._run_forced_final_turn(context=context, run_state=run_state)]

    assert [event for event in events if event.type == EventType.ERROR] == []
    assert len(steering_contents) == 1
    steering = steering_contents[0]
    assert steering.startswith("Your tool-calling budget is exhausted.")
    assert expected_phrase in steering
    assert forbidden_phrase not in steering


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["Reached 5 of 6; one round remains.", ""])
async def test_exhausted_child_remains_incomplete_through_background_consumer(monkeypatch, turn_steps, answer):
    """The relay's partial forced answer must never become a successful background result."""
    from agentflow_core.job_control.background_result import background_result_extra_metadata
    from agentflow_core.workers.background_execution import _consume_background_runner_events

    child = SubAgent(
        name="RelayChild",
        llm_service=SimpleNamespace(),
        max_turns=1,
        llm_config={"model": "openai/gpt-5.4"},
        turn_steps=turn_steps,
    )

    forced_turns: list[str] = []

    async def _partial_turn(request):  # noqa: ANN001, ANN202
        context = request.context
        if request.params.tool_choice != "none":
            # The only budgeted turn asks for a tool, so the run ends in its forced wrap-up.
            lookup = {"id": "c1", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}
            yield None, _chat_turn_result(context, "", tool_calls=[lookup])
            return
        forced_turns.append(answer)
        if answer:
            yield Event.delta(call_id=context.call_id, content=answer), None
        yield None, _chat_turn_result(context, answer)

    async def _noop_dispatch(request):  # noqa: ANN001, ANN202
        if False:
            yield None

    turn_steps.model_turn_script = _partial_turn
    turn_steps.tool_calls_script = _noop_dispatch
    result, status, _run_metadata = await _consume_background_runner_events(
        runner=child.run(input="Continue counting", call_id="child", parent_call_id="parent", root_call_id="parent"),
        conversation_id=None,
        root_call_id="parent",
        job_id="sub_agent_child",
        role="sub-agent",
        tool_call_id="child",
    )
    # The wrap-up ran; an empty wrap-up is retried once before the run gives up.
    assert forced_turns == ([answer] if answer else ["", ""])
    assert status == "failed"
    assert result.get("result") == (answer or None), result
    assert background_result_extra_metadata(result) == {
        "terminal_outcome": "incomplete",
        "stop_reason": "max_turns",
        "truncated": True,
        "max_turns": 1,
        "turns": 1,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("expired_call", [False, True])
async def test_retry_cooldown_beyond_budget_does_not_reopen_provider(monkeypatch, expired_call):
    _close_agent_background_tasks(monkeypatch)
    cooldown = 0.01 if expired_call else 31
    llm = _ScriptedStreamLLM([lambda: [ProviderRateLimitError("cooldown", retry_after=cooldown)]])
    agent = Agent(name="ResilientAgent", llm_service=llm, max_turns=2, llm_config={"model": "openai/gpt-5.4"})
    state = _patch_prepared_run(monkeypatch, agent, max_turns=2)
    if expired_call:
        state.turn_state.turn_stream_started_at = agent_module.time.perf_counter() - agent._llm_timeout - 1
    events = [event async for event in agent.run("work", stream=True, verbose=True, call_id="cooldown_budget")]
    assert llm.calls == 1
    assert not _trace_phase_backoffs(events, "stream_failure_retry")
    assert any(
        event.type == EventType.ERROR and event.content["error_type"] == "ProviderRateLimitError" for event in events
    )


@pytest.mark.asyncio
async def test_retry_wait_observes_cooperative_stop():
    context = _context()
    context.cancellation_token = asyncio.Event()
    asyncio.get_running_loop().call_later(0.001, context.cancellation_token.set)
    agent = Agent(name="ResilientAgent", llm_config={"model": "openai/gpt-5.4"})
    with pytest.raises(OperationCancelled):
        async for _ in agent._emit_turn_retry_backoff(
            context=context,
            phase_name="retry",
            phase_label="Retry",
            status_content={"status": "retrying"},
            attempt=1,
            backoff_seconds=30,
        ):
            pass


@pytest.mark.asyncio
@pytest.mark.parametrize("visible_before_error", [False, True])
async def test_forced_final_retries_without_exposing_partial_output(monkeypatch, turn_steps, visible_before_error):
    agent = Agent(name="ResilientAgent", max_turns=1, llm_config={"model": "openai/gpt-5.4"}, turn_steps=turn_steps)
    context = _context()
    state = _run_state(max_turns=1)
    attempts = 0
    closed = []

    async def process(request):  # noqa: ANN001, ANN202
        context = request.context
        nonlocal attempts
        attempts += 1
        attempt = attempts
        assert request.params.tool_choice == "none"
        try:
            if attempt == 1:
                if visible_before_error:
                    yield Event.delta(call_id=context.call_id, content="partial", seq=context.next_seq()), None
                raise ProviderRateLimitError("busy", status_code=429, retry_after=0)
            yield (
                None,
                ChatTurnResult(
                    content="Finished", tool_calls=[], reasoning="", content_start_seq=1, reasoning_start_seq=None
                ),
            )
        finally:
            closed.append(attempt)

    turn_steps.model_turn_script = process
    events = [event async for event in agent._run_forced_final_turn(context=context, run_state=state)]
    assert not any(event.content == "partial" for event in events)
    assert attempts == 2
    assert state.turn_state.forced_final_attempts == 1
    assert turn_steps.final_records == [("final_no_tools", "Finished")]
    assert closed == list(range(1, attempts + 1))
    assert all(message["role"] != MessageRole.SYSTEM for message in context.conversation_history)


@pytest.mark.asyncio
async def test_closing_forced_final_closes_provider_stream_before_return(monkeypatch):
    steps = ScriptedTurnSteps(write_transcripts=True)
    agent = Agent(name="ResilientAgent", max_turns=1, llm_config={"model": "openai/gpt-5.4"}, turn_steps=steps)
    context = _context()
    state = _run_state(max_turns=1)
    state.turn_state.turn = 1
    closed = False
    waiting = asyncio.Event()

    async def process(request):  # noqa: ANN001, ANN202
        context = request.context
        nonlocal closed
        try:
            yield Event.delta(call_id=context.call_id, content="partial", seq=context.next_seq()), None
            waiting.set()
            await asyncio.Future()
        finally:
            closed = True

    steps.model_turn_script = process
    stream = agent._run_turn_loop(context=context, run_state=state)
    pending = asyncio.ensure_future(anext(stream))
    await asyncio.wait_for(waiting.wait(), timeout=2)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    await stream.aclose()
    assert closed
    assert context.conversation_history == []


@pytest.mark.asyncio
@pytest.mark.parametrize("repeated_violation", [False, True])
async def test_forced_final_repairs_unresolvable_artifact_once(monkeypatch, turn_steps, repeated_violation):
    from agentflow_core.artifacts.writer import ArtifactPresentationContractError

    agent = Agent(name="ResilientAgent", max_turns=1, llm_config={"model": "openai/gpt-5.4"}, turn_steps=turn_steps)
    context = _context()
    state = _run_state(max_turns=1)
    attempts = 0

    async def process(request):  # noqa: ANN001, ANN202
        context = request.context
        nonlocal attempts
        attempts += 1
        assert request.params.tool_choice == "none"
        if attempts == 1 or repeated_violation:
            raise ArtifactPresentationContractError("Artifact does not exist")
        assert any("Remove the unresolved artifact" in str(item["content"]) for item in context.conversation_history)
        yield (
            None,
            ChatTurnResult(
                content="Verified answer", tool_calls=[], reasoning="", content_start_seq=1, reasoning_start_seq=None
            ),
        )

    turn_steps.model_turn_script = process
    if repeated_violation:
        with pytest.raises(ArtifactPresentationContractError):
            _ = [event async for event in agent._run_forced_final_turn(context=context, run_state=state)]
        assert turn_steps.final_records == []
    else:
        events = [event async for event in agent._run_forced_final_turn(context=context, run_state=state)]
        assert any(
            isinstance(event.content, dict) and event.content.get("status") == "repairing_artifact_contract"
            for event in events
        )
        assert turn_steps.final_records == [("final_no_tools", "Verified answer")]
    assert attempts == 2
    assert all(message["role"] != MessageRole.SYSTEM for message in context.conversation_history)


@pytest.mark.asyncio
@pytest.mark.parametrize("forced_final", [False, True])
async def test_completed_model_turn_closes_its_handed_off_phase(monkeypatch, turn_steps, forced_final):
    """A completed wrap-up must not leave the live/durable debug phase running."""
    service = _ScriptedStreamLLM(
        [lambda: [_stream_chunk(content="Completed answer."), _stream_chunk(finish_reason="stop")]]
    )
    agent = Agent(
        name="CompletionPhaseAgent",
        llm_service=service,
        max_turns=1,
        llm_config={"model": "openai/gpt-5.4"},
        turn_steps=turn_steps,
    )
    context = _context(persist_trace_phases=True)
    state = _run_state(max_turns=1)
    state.turn_state.turn = int(forced_final)
    queued_phases: list[Event] = []
    monkeypatch.setattr(turn_loop, "queue_trace_phase_persistence", lambda _context, event: queued_phases.append(event))
    events = [event async for event in agent._run_turn_loop(context=context, run_state=state)]

    starts = [
        event for event in events if event.type == EventType.START and event.content.get("name") == "complete_chat_turn"
    ]
    ends = [
        event
        for event in events
        if event.type == EventType.END and event.metadata.additional_data.get("phase_name") == "complete_chat_turn"
    ]
    assert len(starts) == len(ends) == 1
    assert ends[0].call_id == starts[0].call_id
    assert [event for event in queued_phases if event.call_id == starts[0].call_id] == ends
    assert ends[0].content["success"] is True
    assert state.turn_state.completed is True
    assert turn_steps.final_records == [("final_no_tools" if forced_final else "final", "Completed answer.")]
    assert service.calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("forced_final", [False, True])
@pytest.mark.parametrize("durable_row", [False, True])
async def test_final_transcript_failure_cannot_report_a_completed_turn(monkeypatch, forced_final, durable_row):
    """Ordinary plain-text answers need the same durable acknowledgment as structured output."""
    steps = ScriptedTurnSteps(write_transcripts=True)
    agent = Agent(name="DurabilityAgent", max_turns=1, llm_config={"model": "openai/gpt-5.4"}, turn_steps=steps)
    context = _context()
    state = _run_state(max_turns=1)
    state.turn_state.turn = int(forced_final)
    failure = RuntimeError("terminal transcript unavailable")
    record = AsyncMock(side_effect=failure)
    checkpoint = AsyncMock(side_effect=failure)
    monkeypatch.setattr(agent_module.ExecutionService, "record_agent_text_segment", record)
    monkeypatch.setattr(agent_module.ExecutionService, "checkpoint_assistant_message_state", checkpoint)

    async def completed_provider_turn(request):  # noqa: ANN001, ANN202
        context = request.context
        # The model-completion boundary supplies a persisted conversation, without unrelated pre-turn SQL.
        context.conversation_id = "conv_terminal_failure"
        yield (
            None,
            ChatTurnResult(
                content="An accepted final answer.",
                tool_calls=[],
                reasoning="",
                content_start_seq=7,
                reasoning_start_seq=None,
                durable_text_part_id="existing_segment" if durable_row else None,
            ),
        )

    steps.model_turn_script = completed_provider_turn
    with pytest.raises(RuntimeError, match="terminal transcript unavailable"):
        _ = [event async for event in agent._run_turn_loop(context=context, run_state=state)]
    assert state.turn_state.completed is False
    assert state.turn_state.completed_assistant_turn is None
    assert not any(message.get("role") == MessageRole.ASSISTANT for message in context.conversation_history)
    if durable_row:
        record.assert_not_awaited()  # Never duplicate a row whose final checkpoint failed.
        assert context.assistant_message_state_part_id == "existing_segment"
    else:
        record.assert_awaited_once()


@pytest.mark.asyncio
async def test_terminal_reasoning_failure_cannot_complete_a_plain_answer(monkeypatch):
    steps = ScriptedTurnSteps(write_transcripts=True)
    agent = Agent(
        name="ReasoningDurabilityAgent", max_turns=1, llm_config={"model": "openai/gpt-5.4"}, turn_steps=steps
    )
    context = _context()
    state = _run_state(max_turns=1)
    reason = AsyncMock(side_effect=RuntimeError("reasoning transcript unavailable"))
    monkeypatch.setattr(agent_module.ExecutionService, "record_agent_reasoning_segment", reason)
    text_started, release_text = asyncio.Event(), asyncio.Event()

    async def finish_text(**_kwargs):
        text_started.set()
        await release_text.wait()

    monkeypatch.setattr(agent_module.ExecutionService, "record_agent_text_segment", finish_text)

    async def completed_provider_turn(request):  # noqa: ANN001, ANN202
        context = request.context
        context.conversation_id = "conv_reasoning_failure"
        yield (
            None,
            ChatTurnResult(
                content="An accepted final answer.",
                tool_calls=[],
                reasoning="Private reasoning summary.",
                content_start_seq=7,
                reasoning_start_seq=6,
            ),
        )

    steps.model_turn_script = completed_provider_turn

    async def finish_turn():
        return [event async for event in agent._run_turn_loop(context=context, run_state=state)]

    task = asyncio.create_task(finish_turn())
    try:
        await asyncio.wait_for(text_started.wait(), timeout=1)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not task.done(), "the failed sibling must not release ownership while text is still writing"
    finally:
        release_text.set()
        with pytest.raises(RuntimeError, match="reasoning transcript unavailable"):
            await task
    reason.assert_awaited_once()
    assert state.turn_state.completed is False
    assert state.turn_state.completed_assistant_turn is None


@pytest.mark.asyncio
async def test_terminal_only_reasoning_uses_its_own_sequence(monkeypatch):
    agent = Agent(name="ReasoningSequenceAgent", llm_config={"model": "openai/gpt-5.4"})
    context = ExecutionContext(call_id="reasoning_seq", conversation_id="conv_reasoning_seq", initial_seq=7)
    text_seq = context.next_seq()
    record = AsyncMock()
    monkeypatch.setattr(agent_module.ExecutionService, "record_agent_reasoning_segment", record)
    await agent._record_agent_reasoning_segment(
        context=context, parent_call_id=None, content="Terminal summary.", seq=None, phase="final_reasoning"
    )
    assert record.await_args.kwargs["seq"] == text_seq + 1
    assert record.await_args.kwargs["content"] == "Terminal summary."


def _trace_phase_backoffs(events: list, phase_name: str) -> list[float]:
    return [
        event.content["input"]["backoff_seconds"]
        for event in events
        if event.type == EventType.START
        and isinstance(event.content, dict)
        and event.content.get("role") == "phase"
        and event.content.get("name") == phase_name
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("retry_after", [None, 0.01])
async def test_reasoning_only_stream_timeout_retries_turn_and_refunds_budget(monkeypatch, turn_steps, retry_after):
    _close_agent_background_tasks(monkeypatch)
    llm = _ScriptedStreamLLM(
        [
            lambda: [
                _stream_chunk(reasoning_content="thinking "),
                _stream_chunk(reasoning_content="still thinking"),
                _stream_idle_timeout()
                if retry_after is None
                else ProviderRateLimitError("cooldown", retry_after=retry_after),
            ],
            lambda: [
                _stream_chunk(content="Recovered answer."),
                _stream_chunk(finish_reason="stop"),
            ],
        ]
    )
    agent = Agent(
        name="ResilientAgent",
        llm_service=llm,
        max_turns=2,
        llm_config={"model": "openai/gpt-5.4"},
        turn_steps=turn_steps,
    )
    run_state = _patch_prepared_run(monkeypatch, agent, max_turns=2)

    events = [
        event
        async for event in agent.run(
            "do the work",
            stream=True,
            verbose=True,
            call_id="reasoning_retry",
        )
    ]

    retry_events = [
        event
        for event in events
        if event.type == EventType.REFINEMENT and event.content["status"] == "retrying_stream_failure"
    ]
    terminal_errors = [event for event in events if event.type == EventType.ERROR]
    terminal_ends = [event for event in events if event.type == EventType.END and event.call_id == "reasoning_retry"]

    assert llm.calls == 2
    assert len(llm.response_metadata_inputs) == 2
    assert "previous_response_id" not in llm.response_metadata_inputs[0]
    assert "previous_response_id" not in llm.response_metadata_inputs[1]
    assert len(backoffs := _trace_phase_backoffs(events, "stream_failure_retry")) == 1
    assert 0.25 <= backoffs[0] <= 0.5 if retry_after is None else backoffs[0] == retry_after
    assert len(retry_events) == 1
    assert retry_events[0].content["error_type"] == (
        "StreamIdleTimeout" if retry_after is None else "ProviderRateLimitError"
    )
    assert any(event.type == EventType.DELTA and event.content == "Recovered answer." for event in events)
    assert terminal_errors == []
    assert terminal_ends[-1].content["success"] is True
    assert turn_steps.final_records == [("final", "Recovered answer.")]
    assert run_state.turn_state.completed is True
    assert run_state.turn_state.turn == 1
    assert run_state.turn_state.turn_stream_retries == 0
    assert run_state.turn_budget.remaining_turns(run_state.turn_state.turn) == 1


@pytest.mark.asyncio
async def test_third_consecutive_stream_timeout_is_terminal_original_error(monkeypatch):
    _close_agent_background_tasks(monkeypatch)
    llm = _ScriptedStreamLLM(
        [
            lambda: [_stream_chunk(reasoning_content="one"), _stream_idle_timeout()],
            lambda: [_stream_chunk(reasoning_content="two"), _stream_idle_timeout()],
            lambda: [_stream_chunk(reasoning_content="three"), _stream_idle_timeout()],
            lambda: [
                _stream_chunk(content="Should not run."),
                _stream_chunk(finish_reason="stop"),
            ],
        ]
    )
    agent = Agent(
        name="ResilientAgent",
        llm_service=llm,
        max_turns=5,
        llm_config={"model": "openai/gpt-5.4"},
    )
    run_state = _patch_prepared_run(monkeypatch, agent, max_turns=5)

    events = [
        event
        async for event in agent.run(
            "do the work",
            stream=True,
            verbose=True,
            call_id="stream_retry_limit",
        )
    ]

    retry_events = [
        event
        for event in events
        if event.type == EventType.REFINEMENT and event.content.get("status") == "retrying_stream_failure"
    ]
    terminal_errors = [event for event in events if event.type == EventType.ERROR]

    assert llm.calls == 3
    assert len(backoffs := _trace_phase_backoffs(events, "stream_failure_retry")) == 2
    assert 0.25 <= backoffs[0] <= 0.5
    assert 0.5 <= backoffs[1] <= 1.0
    assert len(retry_events) == 2
    assert terminal_errors[-1].content["error_type"] == "StreamIdleTimeout"
    assert run_state.turn_state.turn_stream_retries == 2


@pytest.mark.asyncio
async def test_stream_retry_counter_resets_after_productive_tool_turn(monkeypatch, turn_steps):
    agent = Agent(name="ResilientAgent", max_turns=5, llm_config={"model": "openai/gpt-5.4"}, turn_steps=turn_steps)
    context = _context()
    run_state = _run_state(max_turns=5)

    def _tool_turn() -> ChatTurnResult:
        return ChatTurnResult(
            content="",
            tool_calls=[{"id": "c", "type": "function", "function": {"name": "noop", "arguments": "{}"}}],
            reasoning="",
            content_start_seq=1,
            reasoning_start_seq=None,
        )

    def _final_turn() -> ChatTurnResult:
        return ChatTurnResult(
            content="Done.", tool_calls=[], reasoning="", content_start_seq=1, reasoning_start_seq=None
        )

    scripted: list[BaseException | ChatTurnResult] = [
        _stream_idle_timeout(),
        _tool_turn(),
        _stream_idle_timeout(),
        _final_turn(),
    ]

    async def _scripted(request):  # noqa: ANN001, ANN202
        step = scripted.pop(0)
        if isinstance(step, BaseException):
            raise step
        yield None, step

    async def _noop_dispatch(request):  # noqa: ANN001, ANN202
        if False:
            yield None

    turn_steps.model_turn_script = _scripted
    turn_steps.tool_calls_script = _noop_dispatch

    events = [event async for event in agent._run_turn_loop(context=context, run_state=run_state)]

    assert turn_steps.final_records == [("final", "Done.")]
    assert len(backoffs := _trace_phase_backoffs(events, "stream_failure_retry")) == 2
    assert all(0.25 <= delay <= 0.5 for delay in backoffs)
    assert run_state.turn_state.completed is True
    assert run_state.turn_state.turn_stream_retries == 0
    assert scripted == []


@pytest.mark.asyncio
async def test_max_turns_preamble_cannot_become_a_final_answer(monkeypatch, turn_steps):
    """A prior answer survives an empty wrap-up."""
    agent = Agent(name="ResilientAgent", max_turns=1, llm_config={"model": "openai/gpt-5.4"}, turn_steps=turn_steps)
    context = _context()
    run_state = _run_state(max_turns=1)
    supersede = AsyncMock()
    monkeypatch.setattr(agent_module.ExecutionService, "supersede_assistant_message_state", supersede)

    async def _tool_then_empty(request):  # noqa: ANN001, ANN202
        context = request.context
        params = request.params
        # Turn 1: request a tool (consumes the only turn). Forced-final
        # turns (tool_choice == "none") come back empty no matter how often retried.
        if params is not None and params.tool_choice == "none":
            yield (
                None,
                ChatTurnResult(
                    content="",
                    tool_calls=[],
                    reasoning="",
                    content_start_seq=context.next_seq(),
                    reasoning_start_seq=None,
                ),
            )
            return
        yield (
            None,
            ChatTurnResult(
                content="Let me look up those pipeline accounts.",
                tool_calls=[{"id": "c1", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}],
                reasoning="",
                content_start_seq=context.next_seq(),
                reasoning_start_seq=None,
            ),
        )

    async def _empty_executor(*_args, **_kwargs):
        if False:
            yield None

    run_state.executor = SimpleNamespace(execute=_empty_executor)
    monkeypatch.setattr(
        Agent,
        "memory_manager",
        property(lambda _self: SimpleNamespace(config=SimpleNamespace(compaction_threshold_pct=100.0))),
    )
    turn_steps.model_turn_script = _tool_then_empty

    events = [event async for event in agent._run_turn_loop(context=context, run_state=run_state)]

    error_events = [event for event in events if event.type == EventType.ERROR]
    assert len(error_events) == 1
    assert error_events[0].content["error_type"] == "MaxTurnsExhaustedError"
    assert error_events[0].metadata.additional_data["terminal_outcome"] == "incomplete"
    assert turn_steps.final_records == []
    assert run_state.turn_state.completed is False


@pytest.mark.asyncio
@pytest.mark.parametrize("repair", [True, False], ids=["format-repair", "budget-exhaustion"])
async def test_no_tools_turn_cannot_claim_a_discarded_action(turn_steps, repair):
    limit = 3 if repair else 1
    agent = Agent(name="ResilientAgent", max_turns=limit, llm_config={"model": "openai/gpt-5.4"}, turn_steps=turn_steps)
    context = _context()
    state = _run_state(max_turns=limit, response_format={"type": "json_object"} if repair else None)
    state.tools = [_LOOKUP_TOOL]
    choices = []
    dispatched = []
    claim = '{"answer":"I completed another lookup."}'

    async def model(request):
        choices.append(request.params.tool_choice)
        if repair and len(choices) == 2:
            yield None, _chat_turn_result(context, "bad json")
            return
        content = claim if len(choices) > 1 else ""
        if content:
            yield Event.delta(call_id=context.call_id, content=content, seq=context.next_seq()), None
        yield (
            None,
            _chat_turn_result(
                context,
                content,
                tool_calls=[
                    {"id": f"c{len(choices)}", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}
                ],
            ),
        )

    async def dispatch(request):
        dispatched.append(request.turn_result.tool_calls[0]["id"])
        if False:
            yield None

    turn_steps.model_turn_script = model
    turn_steps.tool_calls_script = dispatch
    events = [event async for event in agent._run_turn_loop(context=context, run_state=state)]
    assert choices == ([None, None, "none"] if repair else [None, "none"])
    assert dispatched == ["c1"]
    assert not state.turn_state.completed
    assert turn_steps.final_records == []
    assert not any(event.content == claim for event in events)
    assert [e.content["error_type"] for e in events if e.type == EventType.ERROR] == [
        "GeneratedContentValidationError" if repair else "MaxTurnsExhaustedError"
    ]
