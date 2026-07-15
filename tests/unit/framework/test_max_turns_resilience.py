"""Turn-loop resilience at the max-turns boundary (audit findings C4 + H13,
plus the ADV-2 P0-1 double-persist fix).

These exercise the real ``_run_turn`` / ``_run_turn_loop`` /
``_run_forced_final_turn`` / ``_dispatch_tool_calls`` control flow. Only the
LLM boundary (``_process_chat_turn``) and the persistence boundary
(``_persist_final_assistant_turn``) are substituted — the same seams the
sibling turn-loop tests use — so the assertions cover the actual fix logic,
not a re-implementation of it.

``test_forced_final_fallback_does_not_double_persist`` deliberately does NOT
substitute ``_persist_final_assistant_turn``: it runs the real
``_persist_final_assistant_turn`` / ``_complete_or_record_turn_text`` path
and substitutes only the lowest persistence primitives
(``ExecutionService.checkpoint_assistant_message_state`` /
``record_agent_text_segment`` / ``enqueue_outbox``) — the same seam
``test_agent_durable_streaming.py`` uses — so it pins the actual
durable-row idempotency, not a re-implementation.
"""

import asyncio
from types import SimpleNamespace

import litellm
import pytest

from framework.agents import agent as agent_module
from framework.agents._models import (
    ChatTurnResult,
    LLMCallOverrides,
    RuntimeContextInvariants,
    TurnOutcome,
    TurnState,
    _RunState,
)
from framework.agents.agent import Agent, _segment_part_id
from framework.agents.message_seq import SEQ_KEY, message_seq
from framework.agents.sub_agent import SubAgent
from framework.agents.trace_phases import TracePhase, is_trace_phase_event
from framework.execution.runtime_context import RuntimeContext
from framework.llm.litellm_service import StreamIdleTimeout
from framework.models.enums import MessageRole
from framework.models.executable import EventType, ExecutionContext


def _context(*, persist_trace_phases: bool = False) -> ExecutionContext:
    # ``conversation_id=None`` keeps the real code paths but skips DB writes
    # (segment persistence is gated on a conversation id); the ``_run_turn``
    # control flow and the ``last_assistant_content`` tracking still execute.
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


def _run_state(*, max_turns: int) -> _RunState:
    return _RunState(
        request_context=RuntimeContext(),
        response_chain=None,  # type: ignore[arg-type]  # real-LLM forced-final test lets chat() build its own chain
        executor=SimpleNamespace(),
        params=LLMCallOverrides(),
        system_messages=[],
        tools=[],
        injection_invariants=RuntimeContextInvariants(),
        max_turns=max_turns,
        max_reflection_attempts=0,
        effective_reflection=False,
        original_user_content="do the work",
        reflection_history=[],
        turn_state=TurnState(),
        llmobs_handle=None,
        execution_start=0.0,
    )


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

    monkeypatch.setattr("framework.agents.agent.fire_and_forget", _close)


def _trace_phase_backoffs(events: list, phase_name: str) -> list[float]:
    return [
        event.content["input"]["backoff_seconds"]
        for event in events
        if event.type == EventType.START
        and isinstance(event.content, dict)
        and event.content.get("role") == "phase"
        and event.content.get("name") == phase_name
    ]


def test_turn_stream_non_retryable_exceptions_do_not_inherit_retryable_types():
    overlaps = [
        (non_retryable.__name__, retryable.__name__)
        for non_retryable in agent_module._NON_RETRYABLE_TURN_STREAM_EXCEPTIONS
        for retryable in agent_module._RETRYABLE_TURN_STREAM_EXCEPTIONS
        if issubclass(non_retryable, retryable)
    ]

    assert overlaps == []


@pytest.mark.asyncio
async def test_do_persists_pre_turn_trace_events(monkeypatch):
    agent = Agent(
        name="TracePersistenceAgent",
        llm_service=SimpleNamespace(),
        enable_reflection=False,
        max_turns=0,
    )
    context = _context(persist_trace_phases=True)
    phase = TracePhase.start(context, "prepare_request_context", "Prepare request context")
    trace_events = [phase.start_event(), phase.end_event(context, result={"ready": True})]
    run_state = _run_state(max_turns=0)
    run_state.trace_events = trace_events

    async def _prepare_run(**_kwargs):  # noqa: ANN003
        return run_state

    # Capture the dispatch decision directly rather than asserting on a
    # backgrounded DB write after a drain — the latter is order-/timing-
    # sensitive under asyncio scheduling and can flake. ``cr_frame.f_locals``
    # exposes the ``(context, event)`` arguments bound on the (not-yet-run)
    # coroutine. ``_do``'s ``finally`` also backgrounds ``_log_final_metrics``
    # here, so filter to the trace-phase persistence coroutine.
    dispatched: list[tuple] = []

    def _capture(coro, **_kwargs):
        if coro.cr_code.co_name == "_persist_trace_phase_completion_safe":
            locals_ = coro.cr_frame.f_locals
            dispatched.append((locals_["context"], locals_["event"]))
        coro.close()

    monkeypatch.setattr(agent, "_prepare_run", _prepare_run)
    monkeypatch.setattr("framework.agents.agent.fire_and_forget", _capture)

    events = [event async for event in agent._do("summarize tasks", context, max_turns=0)]

    # Both phase events are still yielded into the stream unchanged...
    assert events == trace_events
    # ...but only the END phase event is dispatched for persistence; the
    # START event is a no-op in persistence and must not be dispatched.
    assert dispatched == [(context, trace_events[1])]


@pytest.mark.asyncio
async def test_do_persists_prepare_failure_trace_events(monkeypatch):
    agent = Agent(
        name="TraceFailureAgent",
        llm_service=SimpleNamespace(),
        enable_reflection=False,
        max_turns=0,
    )
    context = _context(persist_trace_phases=True)
    dispatched: list[tuple] = []

    async def _prepare_request_context(_request_context, _context):  # noqa: ANN001
        raise RuntimeError("request context failed")

    def _capture(coro, **_kwargs):
        if coro.cr_code.co_name == "_persist_trace_phase_completion_safe":
            locals_ = coro.cr_frame.f_locals
            dispatched.append((locals_["context"], locals_["event"]))
        coro.close()

    monkeypatch.setattr(agent, "_prepare_request_context", _prepare_request_context)
    monkeypatch.setattr("framework.agents.agent.fire_and_forget", _capture)

    events = []
    with pytest.raises(RuntimeError, match="request context failed"):
        async for event in agent._do("summarize tasks", context, max_turns=0):
            events.append(event)

    assert [event.type for event in events] == [EventType.START, EventType.END]
    assert all(is_trace_phase_event(event) for event in events)
    assert events[1].content["success"] is False
    assert events[1].content["error_type"] == "RuntimeError"
    assert dispatched == [(context, events[1])]


@pytest.fixture
def captured_persist(monkeypatch):
    """Substitute the persistence boundary; record (phase_text, content)."""
    records: list[tuple[str, str]] = []

    async def _fake_persist_final(self, *, context, turn_result, phase_text, **_kwargs):  # noqa: ANN001, ARG001
        records.append((phase_text, turn_result.content))
        context.conversation_history.append({"role": MessageRole.ASSISTANT, "content": turn_result.content})

    monkeypatch.setattr(Agent, "_persist_final_assistant_turn", _fake_persist_final)
    return records


@pytest.mark.asyncio
async def test_turn_budget_warning_injected_once_on_penultimate_turn_and_removed(monkeypatch, captured_persist):
    class _ToolToolFinalLLM:
        def __init__(self):
            self.calls: list[dict] = []

        async def create_response(self, **kwargs):  # noqa: ANN003
            self.calls.append(kwargs)
            call_number = len(self.calls)

            async def _stream():
                if call_number < 3:
                    yield _stream_chunk(delta_tool_calls=[_tool_call_delta("lookup", call_id=f"c{call_number}")])
                    yield _stream_chunk(finish_reason="tool_calls")
                    return
                yield _stream_chunk(content="Done.")
                yield _stream_chunk(finish_reason="stop")

            return _stream()

    llm = _ToolToolFinalLLM()
    agent = Agent(name="ResilientAgent", llm_service=llm, enable_reflection=False, max_turns=3)
    context = _context()
    context.conversation_history.append({"role": MessageRole.USER, "content": "Do several tool-backed checks."})
    run_state = _run_state(max_turns=3)

    async def _noop_dispatch(self, **_kwargs):  # noqa: ANN001
        if False:
            yield None

    monkeypatch.setattr(Agent, "_dispatch_tool_calls", _noop_dispatch)

    _events = [event async for event in agent._run_turn_loop(context=context, run_state=run_state)]

    def _budget_notes(history: list[dict]) -> list[str]:
        return [
            message["content"]
            for message in history
            if message.get("role") == MessageRole.SYSTEM and str(message.get("content", "")).startswith("Budget note:")
        ]

    sent_messages = [call["messages"] for call in llm.calls]
    assert len(sent_messages) == 3
    assert _budget_notes(sent_messages[0]) == []
    assert _budget_notes(sent_messages[1]) == [agent_module._TURN_BUDGET_WARNING_CONTENT]
    assert _budget_notes(sent_messages[2]) == []
    assert all(message.get("role") != MessageRole.SYSTEM for message in context.conversation_history)
    assert captured_persist == [("final", "Done.")]
    assert run_state.turn_state.completed is True
    assert run_state.turn_state.turn == 3
    assert run_state.turn_state.turn_budget_warning_injected is True


def test_turn_budget_warning_cleanup_removes_copied_transient_message():
    context = _context()
    warning_message = {
        "role": MessageRole.SYSTEM,
        "content": agent_module._TURN_BUDGET_WARNING_CONTENT,
    }
    context.conversation_history.append(dict(warning_message))

    Agent._remove_turn_budget_warning_message(context=context, warning_message=warning_message)

    assert context.conversation_history == []


@pytest.mark.asyncio
async def test_max_turns_zero_does_not_run_forced_final_turn(monkeypatch):
    agent = Agent(name="ResilientAgent", enable_reflection=False, max_turns=0)
    context = _context()
    run_state = _run_state(max_turns=0)

    async def _unexpected_forced_final(self, **_kwargs):  # noqa: ANN001
        raise AssertionError("max_turns=0 must not make an LLM call")
        yield None

    monkeypatch.setattr(Agent, "_run_forced_final_turn", _unexpected_forced_final)

    events = [event async for event in agent._run_turn_loop(context=context, run_state=run_state)]

    assert [event for event in events if not is_trace_phase_event(event)] == []
    assert run_state.turn_state.turn == 0
    assert run_state.turn_state.completed is False


@pytest.mark.asyncio
async def test_max_turns_zero_skips_memory_and_turn_loop(monkeypatch):
    agent = Agent(
        name="ResilientAgent",
        llm_service=SimpleNamespace(),
        enable_reflection=False,
        max_turns=3,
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

    agent.memory_manager.manage_conversation_history = _unexpected_memory_management
    monkeypatch.setattr(agent, "_run_turn_loop", _unexpected_turn_loop)
    monkeypatch.setattr("framework.agents.agent.fire_and_forget", _close_background_coro)

    events = [event async for event in agent._do("do the work", context, max_turns=0)]

    assert [event for event in events if not is_trace_phase_event(event)] == []
    # Fresh user turn appended with no DB seq yet → no ``_seq`` key.
    assert context.conversation_history[-1] == {"role": MessageRole.USER, "content": "do the work"}
    assert SEQ_KEY not in context.conversation_history[-1]
    assert [message_seq(m) for m in context.conversation_history] == [1, 2, None]


@pytest.mark.asyncio
async def test_negative_max_turns_is_rejected_before_history_mutation(monkeypatch):
    agent = Agent(
        name="ResilientAgent",
        llm_service=SimpleNamespace(),
        enable_reflection=False,
        max_turns=3,
    )
    context = _context()

    async def _unexpected_memory_management(*_args, **_kwargs):
        raise AssertionError("invalid max_turns must fail before memory management")

    agent.memory_manager.manage_conversation_history = _unexpected_memory_management
    original_history = list(context.conversation_history)

    with pytest.raises(ValueError, match="max_turns must be greater than or equal to 0"):
        async for _event in agent._do("do the work", context, max_turns=-1):
            pass

    assert context.conversation_history == original_history


@pytest.mark.asyncio
async def test_empty_response_retry_does_not_chain_unusable_response(captured_persist):
    llm = _EmptyThenTextLLM()
    agent = Agent(
        name="ResilientAgent",
        llm_service=llm,
        enable_reflection=False,
        max_turns=2,
    )
    context = _context()
    context.conversation_history.append({"role": MessageRole.USER, "content": "do the work"})
    run_state = _run_state(max_turns=2)

    events = [event async for event in agent._run_turn_loop(context=context, run_state=run_state)]

    assert any(event.type == EventType.DELTA and event.content == "Recovered answer." for event in events)
    assert captured_persist == [("final", "Recovered answer.")]
    assert len(llm.response_metadata_inputs) == 2
    assert "previous_response_id" not in llm.response_metadata_inputs[0]
    assert "previous_response_id" not in llm.response_metadata_inputs[1]


@pytest.mark.asyncio
async def test_provider_stream_failure_ends_stream_trace_phase():
    agent = Agent(
        name="ResilientAgent",
        llm_service=_FailingStreamLLM(),
        enable_reflection=False,
        max_turns=1,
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
            response_chain=run_state.response_chain,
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
async def test_reasoning_only_stream_timeout_retries_turn_and_refunds_budget(monkeypatch, captured_persist):
    _close_agent_background_tasks(monkeypatch)
    llm = _ScriptedStreamLLM(
        [
            lambda: [
                _stream_chunk(reasoning_content="thinking "),
                _stream_chunk(reasoning_content="still thinking"),
                _stream_idle_timeout(),
            ],
            lambda: [
                _stream_chunk(content="Recovered answer."),
                _stream_chunk(finish_reason="stop"),
            ],
        ]
    )
    agent = Agent(name="ResilientAgent", llm_service=llm, enable_reflection=False, max_turns=2)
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
    assert _trace_phase_backoffs(events, "stream_failure_retry") == [0.5]
    assert len(retry_events) == 1
    assert retry_events[0].content["error_type"] == "StreamIdleTimeout"
    assert any(event.type == EventType.DELTA and event.content == "Recovered answer." for event in events)
    assert terminal_errors == []
    assert terminal_ends[-1].content["success"] is True
    assert captured_persist == [("final", "Recovered answer.")]
    assert run_state.turn_state.completed is True
    assert run_state.turn_state.turn == 1
    assert run_state.turn_state.turn_stream_retries == 0
    assert run_state.turn_state.total_turn_stream_retries == 1
    assert run_state.turn_budget.remaining_turns(run_state.turn_state.turn) == 1


@pytest.mark.asyncio
async def test_reflection_buffered_content_stream_timeout_retries_without_leaking_draft(monkeypatch, captured_persist):
    _close_agent_background_tasks(monkeypatch)
    checkpoints: list[dict] = []
    superseded_part_ids: list[str] = []

    async def _enqueue_outbox_and_apply(*_args, **_kwargs):
        return None

    async def _checkpoint_assistant_message_state(**kwargs):
        checkpoints.append(kwargs)
        return SimpleNamespace()

    async def _supersede_assistant_message_state(part_id: str, **_kwargs):
        superseded_part_ids.append(part_id)
        return SimpleNamespace()

    monkeypatch.setattr("framework.agents.agent.enqueue_outbox_and_apply", _enqueue_outbox_and_apply)
    monkeypatch.setattr(
        "framework.agents.agent.ExecutionService.checkpoint_assistant_message_state",
        _checkpoint_assistant_message_state,
    )
    monkeypatch.setattr(
        "framework.agents.agent.ExecutionService.supersede_assistant_message_state",
        _supersede_assistant_message_state,
    )
    llm = _ScriptedStreamLLM(
        [
            lambda: [
                _stream_chunk(content="Draft before judge."),
                _stream_idle_timeout(),
            ],
            lambda: [
                _stream_chunk(content="OK."),
                _stream_chunk(finish_reason="stop"),
            ],
        ]
    )
    agent = Agent(name="ResilientAgent", llm_service=llm, enable_reflection=True, max_turns=2)
    run_state = _patch_prepared_run(monkeypatch, agent, max_turns=2)
    run_state.effective_reflection = True
    run_state.max_reflection_attempts = 1

    events = [
        event
        async for event in agent.run(
            "do the work",
            stream=True,
            verbose=True,
            call_id="reflection_buffered_retry",
            conversation_id="conv_reflection_buffered_retry",
        )
    ]

    retry_events = [
        event
        for event in events
        if event.type == EventType.REFINEMENT and event.content.get("status") == "retrying_stream_failure"
    ]

    assert llm.calls == 2
    assert len(retry_events) == 1
    assert not any(event.type == EventType.DELTA and event.content == "Draft before judge." for event in events)
    assert any(event.type == EventType.DELTA and event.content == "OK." for event in events)
    assert captured_persist == [("final", "OK.")]
    failed_partial_checkpoints = [
        checkpoint for checkpoint in checkpoints if checkpoint.get("stream_state") == "failed_partial"
    ]
    assert len(failed_partial_checkpoints) == 1
    assert failed_partial_checkpoints[0]["content"] == "Draft before judge."
    assert superseded_part_ids == [failed_partial_checkpoints[0]["part_id"]]
    assert run_state.turn_state.turn == 1
    assert run_state.turn_state.total_turn_stream_retries == 1


@pytest.mark.asyncio
async def test_reflection_rejected_draft_does_not_record_final_finish_reason(monkeypatch):
    agent = Agent(name="ResilientAgent", enable_reflection=True, max_turns=2)
    context = _context()
    run_state = _run_state(max_turns=2)
    run_state.effective_reflection = True
    run_state.max_reflection_attempts = 1

    async def _length_limited_draft(self, context, **_kwargs):  # noqa: ANN001, ARG001
        yield (
            None,
            ChatTurnResult(
                content="Draft that reflection rejects. " * 20,
                tool_calls=[],
                reasoning="",
                content_start_seq=1,
                reasoning_start_seq=None,
                finish_reason="length",
            ),
        )

    async def _request_refinement(self, **_kwargs):  # noqa: ANN001, ARG001
        yield None, "refine"

    monkeypatch.setattr(Agent, "_process_chat_turn", _length_limited_draft)
    monkeypatch.setattr(Agent, "_run_reflection", _request_refinement)

    outcomes: list[TurnOutcome] = []
    async for _event, outcome in agent._run_turn(
        context=context, run_state=run_state, conversation_part_ids_appended_as_continuations=set()
    ):
        if outcome is not None:
            outcomes.append(outcome)

    assert outcomes == [TurnOutcome.CONTINUE]
    assert context.get_custom_metrics()["llm_finish_reason_counts"] == {"length": 1}
    assert "final_llm_finish_reason" not in context.get_custom_metrics()
    assert "final_response_truncated" not in context.get_custom_metrics()


@pytest.mark.asyncio
async def test_visible_content_stream_timeout_does_not_retry_and_marks_failed_partial(monkeypatch):
    _close_agent_background_tasks(monkeypatch)
    checkpoints: list[dict] = []

    async def _enqueue_outbox_and_apply(*_args, **_kwargs):
        return None

    async def _checkpoint_assistant_message_state(**kwargs):
        checkpoints.append(kwargs)
        return SimpleNamespace()

    async def _clear_last_response_id(_conversation_id: str) -> None:
        return None

    async def _log_execution_metrics(**_kwargs) -> None:
        return None

    monkeypatch.setattr("framework.agents.agent.enqueue_outbox_and_apply", _enqueue_outbox_and_apply)
    monkeypatch.setattr(
        "framework.agents.agent.ExecutionService.checkpoint_assistant_message_state",
        _checkpoint_assistant_message_state,
    )
    monkeypatch.setattr(
        "framework.services.conversation_service.ConversationService.clear_last_response_id",
        _clear_last_response_id,
    )
    monkeypatch.setattr(
        "framework.services.execution_service.ExecutionService.log_execution_metrics",
        _log_execution_metrics,
    )
    llm = _ScriptedStreamLLM(
        [
            lambda: [
                _stream_chunk(content="Partial answer."),
                _stream_idle_timeout(),
            ],
            lambda: [
                _stream_chunk(content="Should not run."),
                _stream_chunk(finish_reason="stop"),
            ],
        ]
    )
    agent = Agent(name="ResilientAgent", llm_service=llm, enable_reflection=False, max_turns=2)
    _patch_prepared_run(monkeypatch, agent, max_turns=2)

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

    retry_events = [
        event
        for event in events
        if event.type == EventType.REFINEMENT and event.content.get("status") == "retrying_stream_failure"
    ]
    terminal_errors = [event for event in events if event.type == EventType.ERROR]
    failed_partial_checkpoints = [
        checkpoint for checkpoint in checkpoints if checkpoint.get("stream_state") == "failed_partial"
    ]

    assert llm.calls == 1
    assert retry_events == []
    assert any(event.type == EventType.DELTA and event.content == "Partial answer." for event in events)
    assert terminal_errors[-1].content["error_type"] == "StreamIdleTimeout"
    assert failed_partial_checkpoints
    assert failed_partial_checkpoints[-1]["content"] == "Partial answer."
    assert failed_partial_checkpoints[-1]["error_info"]["error_type"] == "StreamIdleTimeout"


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
    agent = Agent(name="ResilientAgent", llm_service=llm, enable_reflection=False, max_turns=2)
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

    retry_events = [
        event
        for event in events
        if event.type == EventType.REFINEMENT and event.content.get("status") == "retrying_stream_failure"
    ]
    terminal_errors = [event for event in events if event.type == EventType.ERROR]

    assert llm.calls == 1
    assert retry_events == []
    assert terminal_errors[-1].content["error_type"] == "AuthenticationError"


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
    agent = Agent(name="ResilientAgent", llm_service=llm, enable_reflection=False, max_turns=5)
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
    assert _trace_phase_backoffs(events, "stream_failure_retry") == [0.5, 1.0]
    assert len(retry_events) == 2
    assert terminal_errors[-1].content["error_type"] == "StreamIdleTimeout"
    assert run_state.turn_state.turn_stream_retries == 2
    assert run_state.turn_state.total_turn_stream_retries == 2


@pytest.mark.asyncio
async def test_stream_retry_counter_resets_after_productive_tool_turn(monkeypatch, captured_persist):
    agent = Agent(name="ResilientAgent", enable_reflection=False, max_turns=5)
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

    async def _scripted(self, context, **_kwargs):  # noqa: ANN001, ARG001
        step = scripted.pop(0)
        if isinstance(step, BaseException):
            raise step
        yield None, step

    async def _noop_dispatch(self, *, context, run_state, turn_result, buffered_events):  # noqa: ANN001, ARG001
        if False:
            yield None

    monkeypatch.setattr(Agent, "_process_chat_turn", _scripted)
    monkeypatch.setattr(Agent, "_dispatch_tool_calls", _noop_dispatch)

    events = [event async for event in agent._run_turn_loop(context=context, run_state=run_state)]

    assert captured_persist == [("final", "Done.")]
    assert _trace_phase_backoffs(events, "stream_failure_retry") == [0.5, 0.5]
    assert run_state.turn_state.completed is True
    assert run_state.turn_state.turn_stream_retries == 0
    assert run_state.turn_state.total_turn_stream_retries == 2
    assert scripted == []


@pytest.mark.asyncio
async def test_max_turns_with_prior_work_falls_back_to_last_answer(monkeypatch, captured_persist):
    """C4: a productive run whose forced wrap-up turn stays empty must still
    deliver the agent's last substantive answer, not a bare error."""
    agent = Agent(name="ResilientAgent", enable_reflection=False, max_turns=1)
    context = _context()
    run_state = _run_state(max_turns=1)
    # Simulate prior productive work: the agent already streamed this answer
    # to the user during an earlier tool-calling turn.
    run_state.turn_state.last_assistant_content = "I analyzed the Q3 pipeline and found three at-risk deals."
    run_state.turn_state.last_assistant_finish_reason = "length"

    async def _tool_then_empty(self, context, params=None, **_kwargs):  # noqa: ANN001, ARG001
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
                content="",
                tool_calls=[{"id": "c1", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}],
                reasoning="",
                content_start_seq=context.next_seq(),
                reasoning_start_seq=None,
            ),
        )

    async def _noop_dispatch(self, **_kwargs):  # noqa: ANN001
        if False:
            yield None

    monkeypatch.setattr(Agent, "_process_chat_turn", _tool_then_empty)
    monkeypatch.setattr(Agent, "_dispatch_tool_calls", _noop_dispatch)

    events = [event async for event in agent._run_turn_loop(context=context, run_state=run_state)]

    error_events = [e for e in events if e.type == EventType.ERROR]
    status_events = [
        event
        for event in events
        if event.type == EventType.REFINEMENT
        and isinstance(event.content, dict)
        and event.content.get("status") == "response_length_limit_reached"
    ]
    assert error_events == [], "max-turns with prior work must not emit a bare error"
    assert len(status_events) == 1
    assert captured_persist == [("final_no_tools", "I analyzed the Q3 pipeline and found three at-risk deals.")]
    assert context.get_custom_metrics()["final_llm_finish_reason"] == "length"
    assert context.get_custom_metrics()["final_response_truncated"] is True
    assert run_state.turn_state.completed is True


@pytest.mark.asyncio
async def test_forced_final_steers_and_retries_then_succeeds(monkeypatch, captured_persist):
    """C4: the forced wrap-up turn is steered with a system instruction and
    retried on empty; a non-empty retry produces the final answer. The
    wrap-up keeps the run's tools attached while tool_choice="none" forbids
    further calls."""
    lookup_tool_definition = {
        "type": "function",
        "function": {"name": "lookup", "description": "Look things up", "parameters": {"type": "object"}},
    }
    agent = Agent(name="ResilientAgent", enable_reflection=False, max_turns=1)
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

    async def _process(  # noqa: ANN001, ARG001
        self,
        context,
        params=None,
        tools=None,
        system_messages=None,
        **_kwargs,
    ):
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

    async def _noop_dispatch(self, **_kwargs):  # noqa: ANN001
        if False:
            yield None

    monkeypatch.setattr(Agent, "_process_chat_turn", _process)
    monkeypatch.setattr(Agent, "_dispatch_tool_calls", _noop_dispatch)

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
    assert "Tool Usage Rules" not in final_prompt
    assert all(m.get("role") != MessageRole.SYSTEM for m in context.conversation_history), (
        "forced-final steering must not persist into conversation history"
    )
    progress_events = [
        e for e in events if e.type == EventType.REFINEMENT and e.content.get("status") == "retrying_empty_response"
    ]
    assert len(progress_events) == 1, "an empty-retry must surface a progress event before the backoff"
    assert captured_persist == [("final_no_tools", "Here is the summary of what I found.")]
    assert run_state.turn_state.completed is True


@pytest.mark.asyncio
async def test_forced_final_provider_request_preserves_system_prompt_after_tool_turn(monkeypatch, captured_persist):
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
        enable_reflection=False,
        max_turns=1,
    )
    context = _context()
    context.conversation_history.append({"role": MessageRole.USER, "content": "Look up the renewal risk."})
    run_state = _run_state(max_turns=1)
    run_state.tools = [lookup_tool_definition]
    run_state.request_context.system_prompt_override = system_prompt
    run_state.system_messages = agent._build_system_messages(request_context=run_state.request_context)
    assert run_state.system_messages
    assert system_prompt in run_state.system_messages[0]["content"]

    async def _noop_dispatch(self, **_kwargs):  # noqa: ANN001
        if False:
            yield None

    monkeypatch.setattr(Agent, "_dispatch_tool_calls", _noop_dispatch)

    events = [event async for event in agent._run_turn_loop(context=context, run_state=run_state)]

    assert any(event.type == EventType.DELTA for event in events)
    assert captured_persist == [("final_no_tools", "Here is the final summary.")]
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
async def test_forced_final_low_turn_partial_work_discloses_unfinished_part(monkeypatch, captured_persist):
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
    agent = Agent(name="ResilientAgent", llm_service=llm, enable_reflection=False, max_turns=1)
    context = _context()
    context.conversation_history.append(
        {"role": MessageRole.USER, "content": "Do part 1, part 2, and part 3 before answering."}
    )
    run_state = _run_state(max_turns=1)
    run_state.tools = [lookup_tool_definition]

    async def _partial_dispatch(self, *, context, **_kwargs):  # noqa: ANN001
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

    monkeypatch.setattr(Agent, "_dispatch_tool_calls", _partial_dispatch)

    events = [event async for event in agent._run_turn_loop(context=context, run_state=run_state)]

    assert len(llm.calls) == 2
    assert llm.calls[-1]["tool_choice"] == "none"
    assert any(event.type == EventType.DELTA for event in events)
    assert captured_persist == [("final_no_tools", final_answer)]
    persisted_answer = captured_persist[0][1]
    assert "Part 3 was not completed" in persisted_answer
    assert "concrete next step" in persisted_answer
    assert run_state.turn_state.completed is True


@pytest.mark.asyncio
async def test_forced_final_request_uses_tool_choice_none_prompt_and_keeps_tool_history(captured_persist):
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
        enable_reflection=False,
        max_turns=1,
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
    assert captured_persist == [("final_no_tools", "Here is the summary from the gathered information.")]
    assert len(llm.calls) == 1
    call = llm.calls[0]
    assert call["tools"] == [lookup_tool_definition]
    assert call["tool_choice"] == "none"
    sent_messages = call["messages"]
    system_messages = [message for message in sent_messages if message.get("role") == MessageRole.SYSTEM]
    assert len(system_messages) == 2
    assert sent_messages[0]["role"] == MessageRole.SYSTEM
    assert system_prompt in sent_messages[0]["content"]
    assert sent_messages[-1]["role"] == MessageRole.SYSTEM
    final_prompt = sent_messages[-1]["content"]
    assert "tool-calling budget is exhausted" in final_prompt
    assert "Do not attempt further tool calls" in final_prompt
    assert "Be explicit about completeness" in final_prompt
    assert "state what was finished and verified" in final_prompt
    assert "do not present partial results as a complete answer" in final_prompt
    assert "Tool Usage Rules" not in final_prompt
    assert "Use tools proactively" not in final_prompt
    assert any(message.get("tool_calls") for message in sent_messages), "prior tool calls stay as history"
    assert any(message.get("role") == MessageRole.TOOL for message in sent_messages), (
        "prior tool results stay as history"
    )
    assert all(message.get("role") != MessageRole.SYSTEM for message in context.conversation_history), (
        "forced-final steering must not persist into conversation history"
    )


@pytest.mark.asyncio
async def test_forced_final_length_status_event_matches_event_iterator_contract(monkeypatch):
    agent = Agent(name="ResilientAgent", enable_reflection=False, max_turns=1)
    context = _context()
    run_state = _run_state(max_turns=1)

    async def _length_limited_turn(self, context, **_kwargs):  # noqa: ANN001, ARG001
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

    persisted: list[ChatTurnResult] = []

    async def _fake_persist_final_assistant_turn(**kwargs):
        persisted.append(kwargs["turn_result"])

    monkeypatch.setattr(Agent, "_process_chat_turn", _length_limited_turn)
    monkeypatch.setattr(agent, "_persist_final_assistant_turn", _fake_persist_final_assistant_turn)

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
    assert persisted and persisted[0].finish_reason == "length"
    assert context.get_custom_metrics()["llm_finish_reason_counts"] == {"length": 1}
    assert context.get_custom_metrics()["final_response_truncated"] is True


@pytest.mark.asyncio
async def test_forced_final_cleanup_removes_steering_prompt_on_error(monkeypatch):
    agent = Agent(name="ResilientAgent", enable_reflection=False, max_turns=1)
    context = ExecutionContext(
        call_id="root_call_1",
        root_call_id="root_call_1",
        conversation_history=[
            {"role": MessageRole.USER, "content": "Look up the renewal risk.", SEQ_KEY: 1},
            {"role": MessageRole.ASSISTANT, "content": "Working on it.", SEQ_KEY: 2},
        ],
    )
    run_state = _run_state(max_turns=1)

    async def _probe_then_raise(self, context, params=None, **_kwargs):  # noqa: ANN001, ARG001
        assert params is not None and params.tool_choice == "none"
        forced_index = len(context.conversation_history) - 1
        # Temporary steering turn carries no ``_seq``.
        assert context.conversation_history[forced_index]["role"] == MessageRole.SYSTEM
        assert SEQ_KEY not in context.conversation_history[forced_index]
        raise RuntimeError("forced-final cleanup probe")
        yield None

    monkeypatch.setattr(Agent, "_process_chat_turn", _probe_then_raise)

    with pytest.raises(RuntimeError, match="forced-final cleanup probe"):
        _events = [event async for event in agent._run_forced_final_turn(context=context, run_state=run_state)]

    assert all(message.get("role") != MessageRole.SYSTEM for message in context.conversation_history)
    # Retained turns keep their stamped seqs.
    assert [message_seq(m) for m in context.conversation_history] == [1, 2]


@pytest.mark.asyncio
async def test_forced_final_cleanup_skips_when_prompt_was_already_removed(monkeypatch):
    agent = Agent(name="ResilientAgent", enable_reflection=False, max_turns=1)
    context = ExecutionContext(
        call_id="root_call_1",
        root_call_id="root_call_1",
        conversation_history=[
            {"role": MessageRole.USER, "content": "Look up the renewal risk.", SEQ_KEY: 1},
            {"role": MessageRole.ASSISTANT, "content": "Working on it.", SEQ_KEY: 2},
        ],
    )
    run_state = _run_state(max_turns=1)

    async def _remove_prompt_then_raise(self, context, params=None, **_kwargs):  # noqa: ANN001, ARG001
        assert params is not None and params.tool_choice == "none"
        assert context.conversation_history[-1]["role"] == MessageRole.SYSTEM
        context.conversation_history.pop()
        raise RuntimeError("forced-final missing prompt cleanup probe")
        yield None

    monkeypatch.setattr(Agent, "_process_chat_turn", _remove_prompt_then_raise)

    with pytest.raises(RuntimeError, match="forced-final missing prompt cleanup probe"):
        _events = [event async for event in agent._run_forced_final_turn(context=context, run_state=run_state)]

    assert all(message.get("role") != MessageRole.SYSTEM for message in context.conversation_history)
    assert [message_seq(m) for m in context.conversation_history] == [1, 2]


@pytest.mark.asyncio
async def test_max_turns_with_no_prior_work_still_errors(monkeypatch, captured_persist):
    """C4: with genuinely nothing to fall back to, fail loud — the bare
    MaxTurnsExhaustedError is still emitted (no silent empty completion)."""
    agent = Agent(name="ResilientAgent", enable_reflection=False, max_turns=1)
    context = _context()
    run_state = _run_state(max_turns=1)

    async def _always_empty(self, context, params=None, **_kwargs):  # noqa: ANN001, ARG001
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

    async def _noop_dispatch(self, **_kwargs):  # noqa: ANN001
        if False:
            yield None

    monkeypatch.setattr(Agent, "_process_chat_turn", _always_empty)
    monkeypatch.setattr(Agent, "_dispatch_tool_calls", _noop_dispatch)

    events = [event async for event in agent._run_turn_loop(context=context, run_state=run_state)]

    error_events = [e for e in events if e.type == EventType.ERROR]
    assert len(error_events) == 1
    assert error_events[0].content["error_type"] == "MaxTurnsExhaustedError"
    assert captured_persist == []
    assert run_state.turn_state.completed is False


@pytest.mark.asyncio
async def test_transient_empty_response_does_not_consume_turn_budget(monkeypatch, captured_persist):
    """H13: a transient empty LLM response is retried without burning one of
    the user's max_turns, and surfaces a progress event before the backoff."""
    agent = Agent(name="ResilientAgent", enable_reflection=False, max_turns=2)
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

    async def _scripted(self, context, **_kwargs):  # noqa: ANN001, ARG001
        yield None, scripted.pop(0)

    monkeypatch.setattr(Agent, "_process_chat_turn", _scripted)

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
    assert captured_persist == [("final", "First substantive answer.")]
    assert run_state.turn_state.completed is True


@pytest.mark.asyncio
async def test_empty_response_counter_resets_after_productive_turn(monkeypatch, captured_persist):
    """A long, healthy run that hits scattered empty blips between productive
    turns must not die: the counter resets on output, so the cap bounds
    *consecutive* empties rather than accumulating run-wide."""
    agent = Agent(name="ResilientAgent", enable_reflection=False, max_turns=10)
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

    async def _scripted(self, context, **_kwargs):  # noqa: ANN001, ARG001
        yield None, scripted.pop(0)

    async def _noop_dispatch(self, *, context, run_state, turn_result, buffered_events):  # noqa: ANN001, ARG001
        if False:
            yield None

    monkeypatch.setattr(Agent, "_process_chat_turn", _scripted)
    monkeypatch.setattr(Agent, "_dispatch_tool_calls", _noop_dispatch)

    events = [event async for event in agent._run_turn_loop(context=context, run_state=run_state)]

    # The run reached the final answer instead of erroring on a lifetime cap.
    assert captured_persist == [("final", "Done.")]
    assert run_state.turn_state.completed is True
    assert run_state.turn_state.empty_response_retries == 0
    # All scripted turns were consumed.
    assert scripted == []
    assert any(e.type == EventType.REFINEMENT and e.content.get("status") == "retrying_empty_response" for e in events)


@pytest.mark.asyncio
async def test_dispatch_tool_calls_records_last_assistant_content(monkeypatch):
    """C4 wiring: the real ``_dispatch_tool_calls`` must capture the pre-tool
    preamble so the forced-final fallback has something to surface."""
    agent = Agent(name="ResilientAgent", enable_reflection=False, max_turns=3)
    context = _context()
    run_state = _run_state(max_turns=3)

    async def _empty_executor(*_args, **_kwargs):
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

    # Real ``_dispatch_tool_calls``; ``conversation_id`` is None so the
    # tracking line runs but no DB write is attempted.
    async for _event in agent._dispatch_tool_calls(
        context=context,
        run_state=run_state,
        turn_result=turn_result,
        buffered_events=[],
    ):
        pass

    assert (
        run_state.turn_state.last_assistant_content
        == "Working on it — pulled the account list, checking ownership next."
    )
    # No durable streaming row on this turn_result, so the fallback idempotency
    # key is the deterministic outbox part id the pre-tool text would persist
    # under — never None.
    assert run_state.turn_state.last_assistant_part_id == _segment_part_id(context, "outbox_text", pretool_seq)
    # The pre-tool preamble is flushed to the live stream, so the forced-final
    # fallback must treat it as already streamed.
    assert run_state.turn_state.last_assistant_content_streamed is True


@pytest.mark.asyncio
async def test_dispatch_tool_calls_emits_trace_phase(monkeypatch):
    agent = Agent(name="TraceDispatchAgent", enable_reflection=False, max_turns=3)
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


@pytest.mark.asyncio
async def test_forced_final_fallback_does_not_double_persist(monkeypatch):
    """ADV-2 P0-1: a max_turns run whose forced wrap-up stays empty falls
    back to the pre-tool answer the agent already streamed. That answer was
    ALREADY persisted (durable streaming row) and ALREADY appended to
    history by ToolExecutor — surfacing it again must NOT write a second
    ``agent_text`` row, nor end ``conversation_history`` with a duplicated
    assistant turn (which would make the model replay a doubled answer).

    Runs the real ``_persist_final_assistant_turn`` /
    ``_complete_or_record_turn_text`` path; only the lowest persistence
    primitives are substituted.
    """
    answer = "I analyzed the Q3 pipeline and found three at-risk deals."
    pretool_part_id = "seg_pretool0001"

    agent = Agent(name="ResilientAgent", enable_reflection=False, max_turns=1)
    context = ExecutionContext(
        call_id="root_call_1",
        root_call_id="root_call_1",
        conversation_id="conv_dup_persist",
        conversation_history=[],
    )
    run_state = _run_state(max_turns=1)

    # Real ToolExecutor appends the pre-tool assistant turn to history before
    # tools run; replicate that here since the executor is stubbed out below.
    async def _empty_executor(*_args, **_kwargs):
        context.conversation_history.append(
            {
                "role": MessageRole.ASSISTANT,
                "content": answer,
                "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}],
            }
        )
        if False:
            yield None

    run_state.executor = SimpleNamespace(execute=_empty_executor)
    # Neutralize post-tool compaction so the real ``_dispatch_tool_calls``
    # body runs without standing up the LLM service.
    monkeypatch.setattr(
        Agent,
        "memory_manager",
        property(lambda _self: SimpleNamespace(config=SimpleNamespace(compaction_threshold_pct=100.0))),
    )

    # Turn 1: pre-tool preamble + tool call. ``durable_text_part_id`` is set
    # exactly as production streaming sets it for a root agent.
    async def _pretool_then_empty(self, context, params=None, **_kwargs):  # noqa: ANN001, ARG001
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
                content=answer,
                tool_calls=[{"id": "c1", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}],
                reasoning="",
                content_start_seq=context.next_seq(),
                reasoning_start_seq=None,
                durable_text_part_id=pretool_part_id,
            ),
        )

    monkeypatch.setattr(Agent, "_process_chat_turn", _pretool_then_empty)

    # Lowest persistence seam. ``checkpoint_assistant_message_state`` is the
    # idempotent path (updates the existing streamed row in place);
    # ``record_agent_text_segment`` is the ONLY primitive that creates a
    # fresh ``agent_text`` row — a second invocation here is the duplicate.
    checkpoint_calls: list[str] = []
    record_calls: list[str] = []

    async def _fake_checkpoint(*, part_id, content, **_kwargs):  # noqa: ANN001
        checkpoint_calls.append(part_id)
        return SimpleNamespace(id=part_id, content=content)

    async def _fake_record(*, content, part_id=None, **_kwargs):  # noqa: ANN001
        record_calls.append(content)
        return SimpleNamespace(id=part_id or "generated")

    async def _fail_enqueue(*_args, **_kwargs):
        raise AssertionError(
            "fallback persist must reuse the durable part id and checkpoint it idempotently, "
            "not enqueue a new text segment"
        )

    monkeypatch.setattr("framework.agents.agent.ExecutionService.checkpoint_assistant_message_state", _fake_checkpoint)
    monkeypatch.setattr("framework.agents.agent.ExecutionService.record_agent_text_segment", _fake_record)
    monkeypatch.setattr("framework.agents.agent.enqueue_outbox", _fail_enqueue)

    events = [event async for event in agent._run_turn_loop(context=context, run_state=run_state)]

    error_events = [e for e in events if e.type == EventType.ERROR]
    assert error_events == [], "max-turns with prior streamed work must not emit a bare error"
    assert run_state.turn_state.completed is True

    # Exactly ONE durable agent_text row for the answer: the pre-tool
    # streaming row, checkpointed (idempotently) by both the pre-tool persist
    # and the forced-final fallback under the SAME part id. Zero fresh rows.
    assert record_calls == [], (
        f"fallback wrote a duplicate agent_text row via record_agent_text_segment: {record_calls!r}"
    )
    assert checkpoint_calls == [pretool_part_id, pretool_part_id], (
        f"expected the pre-tool and fallback persist to both checkpoint the same durable part "
        f"{pretool_part_id!r}; got {checkpoint_calls!r}"
    )

    # History must NOT end with the answer twice — ToolExecutor appended it
    # once (pre-tool turn); the fallback persist must not append it again.
    assistant_turns = [
        m for m in context.conversation_history if m.get("role") == MessageRole.ASSISTANT and m.get("content") == answer
    ]
    assert len(assistant_turns) == 1, (
        f"the fallback answer appears {len(assistant_turns)} times in conversation_history; "
        f"a duplicated trailing assistant turn makes the model replay a doubled answer. "
        f"History: {context.conversation_history!r}"
    )


@pytest.mark.asyncio
async def test_forced_final_fallback_does_not_double_persist_for_sub_agent(monkeypatch):
    """Item 1: a sub-agent has durable streaming disabled
    (``parent_call_id`` is set), so its pre-tool text never gets a
    ``durable_text_part_id`` — it is persisted via the OUTBOX under a
    deterministic ``outbox_text`` part id instead. When a max_turns run's
    forced wrap-up stays empty and falls back to that pre-tool answer, the
    fallback must checkpoint THAT SAME outbox part id (idempotent update),
    not write a fresh ``agent_text`` row.

    Runs the real ``_dispatch_tool_calls`` /
    ``_persist_final_assistant_turn`` / ``_complete_or_record_turn_text``
    path; only the lowest persistence primitives are substituted.
    """
    answer = "Pulled the account list; three deals are at risk."

    sub_agent = SubAgent(name="ChildAgent", llm_service=SimpleNamespace(), max_turns=1)
    context = ExecutionContext(
        call_id="child_call_1",
        parent_call_id="parent_call_1",
        root_call_id="root_call_1",
        conversation_id="conv_sub_dup_persist",
        conversation_history=[],
    )
    run_state = _run_state(max_turns=1)

    async def _empty_executor(*_args, **_kwargs):
        context.conversation_history.append(
            {
                "role": MessageRole.ASSISTANT,
                "content": answer,
                "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}],
            }
        )
        if False:
            yield None

    run_state.executor = SimpleNamespace(execute=_empty_executor)
    monkeypatch.setattr(
        Agent,
        "memory_manager",
        property(lambda _self: SimpleNamespace(config=SimpleNamespace(compaction_threshold_pct=100.0))),
    )

    pretool_seq = context.next_seq()
    expected_outbox_part_id = _segment_part_id(context, "outbox_text", pretool_seq)

    async def _pretool_then_empty(self, context, params=None, **_kwargs):  # noqa: ANN001, ARG001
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
        # Sub-agent: no durable streaming row, so ``durable_text_part_id`` is None.
        yield (
            None,
            ChatTurnResult(
                content=answer,
                tool_calls=[{"id": "c1", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}],
                reasoning="",
                content_start_seq=pretool_seq,
                reasoning_start_seq=None,
                durable_text_part_id=None,
            ),
        )

    monkeypatch.setattr(Agent, "_process_chat_turn", _pretool_then_empty)

    checkpoint_calls: list[str] = []
    record_calls: list[str] = []
    enqueue_part_ids: list[str] = []

    async def _fake_checkpoint(*, part_id, content, **_kwargs):  # noqa: ANN001
        checkpoint_calls.append(part_id)
        # The pre-tool outbox row exists by the time the fallback checkpoints
        # it, so the update succeeds and the fallback never duplicates.
        return SimpleNamespace(id=part_id, content=content)

    async def _fake_record(*, content, part_id=None, **_kwargs):  # noqa: ANN001
        record_calls.append(content)
        return SimpleNamespace(id=part_id or "generated")

    async def _fake_enqueue(handler, payload, **_kwargs):  # noqa: ANN001, ARG001
        enqueue_part_ids.append(payload.get("part_id"))

    monkeypatch.setattr("framework.agents.agent.ExecutionService.checkpoint_assistant_message_state", _fake_checkpoint)
    monkeypatch.setattr("framework.agents.agent.ExecutionService.record_agent_text_segment", _fake_record)
    monkeypatch.setattr("framework.agents.agent.enqueue_outbox", _fake_enqueue)

    events = [event async for event in sub_agent._run_turn_loop(context=context, run_state=run_state)]

    error_events = [e for e in events if e.type == EventType.ERROR]
    assert error_events == [], "max-turns with prior streamed work must not emit a bare error"
    assert run_state.turn_state.completed is True

    # The pre-tool text was persisted via the outbox under the deterministic
    # part id, and the fallback captured exactly that id.
    assert enqueue_part_ids == [expected_outbox_part_id], (
        f"pre-tool persist used an unexpected outbox part id: {enqueue_part_ids!r}"
    )
    assert run_state.turn_state.last_assistant_part_id == expected_outbox_part_id

    # The fallback checkpoints the SAME outbox row idempotently — no fresh
    # ``agent_text`` row.
    assert record_calls == [], (
        f"fallback wrote a duplicate agent_text row via record_agent_text_segment: {record_calls!r}"
    )
    assert checkpoint_calls == [expected_outbox_part_id], (
        f"expected the fallback persist to checkpoint the pre-tool outbox part "
        f"{expected_outbox_part_id!r}; got {checkpoint_calls!r}"
    )

    assistant_turns = [
        m for m in context.conversation_history if m.get("role") == MessageRole.ASSISTANT and m.get("content") == answer
    ]
    assert len(assistant_turns) == 1, (
        f"the fallback answer appears {len(assistant_turns)} times in conversation_history. "
        f"History: {context.conversation_history!r}"
    )
