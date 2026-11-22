"""Reflection turn-budget extension and all-candidate coverage.

These drive the real ``_run_turn`` / ``_run_turn_loop`` control flow. Only the
LLM boundary (``_process_chat_turn``), the reflection judge (``reflect``), and
the persistence boundary (``_persist_final_assistant_turn``) are substituted —
the same seams the sibling turn-loop tests use — so the assertions cover the
actual gating/extension logic, not a re-implementation of it.
"""

import asyncio
from types import SimpleNamespace

import pytest

from framework.agents._models import (
    ChatTurnResult,
    LLMCallOverrides,
    RuntimeContextInvariants,
    TurnState,
    _RunState,
)
from framework.agents.agent import Agent
from framework.execution.runtime_context import RuntimeContext
from framework.models.executable import Event, EventType, ExecutionContext
from framework.tools.runtime_context import ToolRuntimeContext

pytestmark = [pytest.mark.unit, pytest.mark.smoke]

_DRAFT = "A substantive multi-sentence answer the judge evaluates before approving or rejecting it."


def _context() -> ExecutionContext:
    return ExecutionContext(call_id="root_call_1", root_call_id="root_call_1", conversation_history=[])


def _run_state(*, max_turns: int, max_reflection_attempts: int) -> _RunState:
    return _RunState(
        request_context=SimpleNamespace(),
        response_chain=SimpleNamespace(),
        executor=SimpleNamespace(),
        params=LLMCallOverrides(),
        system_messages=[],
        tools=[],
        injection_invariants=RuntimeContextInvariants(),
        max_turns=max_turns,
        max_reflection_attempts=max_reflection_attempts,
        effective_reflection=True,
        original_user_content="hi",
        reflection_history=[],
        turn_state=TurnState(),
        llmobs_handle=None,
        execution_start=0.0,
    )


@pytest.fixture
def captured_persist(monkeypatch):
    records: list[tuple[str, str, bool]] = []

    async def _fake_persist_final(self, *, context, turn_result, phase_text, will_reflect, **_kwargs):  # noqa: ANN001, ARG001
        records.append((phase_text, turn_result.content, will_reflect))

    monkeypatch.setattr(Agent, "_persist_final_assistant_turn", _fake_persist_final)
    return records


def _content_turn(content: str):
    async def _process(self, context, **_kwargs):  # noqa: ANN001, ARG001
        yield (
            None,
            ChatTurnResult(
                content=content,
                tool_calls=[],
                reasoning="",
                content_start_seq=context.next_seq(),
                reasoning_start_seq=None,
            ),
        )

    return _process


def _scripted_reflect(outcomes: list[tuple[str, str]]):
    """Build a ``reflect`` stub yielding START/END with scripted verdicts."""
    remaining = list(outcomes)

    async def _reflect(self, response, original_query, conversation_history=None, *, call_id=None, **_kwargs):  # noqa: ANN001, ARG001
        if not remaining:
            raise AssertionError("reflect() invoked beyond configured outcomes")
        outcome, critique = remaining.pop(0)
        yield Event.start(call_id=call_id, name="reflection", role="capability", input={}, seq=0)
        yield Event.end(call_id=call_id, result={"outcome": outcome, "critique": critique}, seq=1)

    return _reflect


@pytest.mark.asyncio
async def test_reflection_tool_resolves_internal_tool_without_registering_it(monkeypatch):
    agent = Agent(name="ReflectAgent", enable_reflection=False)
    captured: dict[str, object] = {}
    request_context = RuntimeContext(memory_enabled=True, knowledge_bases=["kb-1"], skills=["skill-1"])
    cancellation_token = asyncio.Event()

    class _ReflectionTool:
        name = "reflection"

        async def run(self, **kwargs):  # noqa: ANN001
            captured.update(kwargs)
            yield Event.end(
                call_id=kwargs["runtime"].execution.call_id,
                result={"outcome": "passed", "critique": ""},
                seq=1,
            )

    monkeypatch.setattr("tools.internal.reflection.get_reflection_tool", lambda: _ReflectionTool())

    events = [
        event
        async for event in agent._run_reflection_tool(
            {"response": "ok", "original_query": "question"},
            call_id="reflection_1",
            request_context=request_context,
            cancellation_token=cancellation_token,
        )
    ]

    assert events[-1].type == EventType.END
    assert events[-1].content["result"] == {"outcome": "passed", "critique": ""}
    captured_runtime = captured["runtime"]
    assert isinstance(captured_runtime, ToolRuntimeContext)
    assert captured_runtime.execution.call_id == "reflection_1"
    assert captured_runtime.resources.knowledge_bases == ("kb-1",)
    assert captured_runtime.resources.skills == ("skill-1",)
    assert captured_runtime.cancellation_token is cancellation_token
    assert agent.tool_manager.get_tool("reflection") is None


@pytest.mark.asyncio
async def test_reflection_refine_extends_turn_budget_so_run_is_not_forced_final(monkeypatch, captured_persist):
    """#6: a reject-then-approve reflection on a single-``max_turns`` run must
    reach the approved answer, not be diverted into the forced-final wrap-up."""
    agent = Agent(name="ReflectAgent", enable_reflection=True, max_turns=1)
    context = _context()
    run_state = _run_state(max_turns=1, max_reflection_attempts=3)

    async def _unexpected_forced_final(self, **_kwargs):  # noqa: ANN001
        raise AssertionError("the refine turn must get its budget back instead of forcing a final wrap-up")
        yield None

    async def _noop_dispatch(self, **_kwargs):  # noqa: ANN001
        if False:
            yield None

    monkeypatch.setattr(Agent, "_process_chat_turn", _content_turn(_DRAFT))
    monkeypatch.setattr(Agent, "reflect", _scripted_reflect([("failed", "needs work"), ("passed", "")]))
    monkeypatch.setattr(Agent, "_dispatch_tool_calls", _noop_dispatch)
    monkeypatch.setattr(Agent, "_run_forced_final_turn", _unexpected_forced_final)

    events = [event async for event in agent._run_turn_loop(context=context, run_state=run_state)]

    reject_events = [
        e
        for e in events
        if e.type == EventType.REFINEMENT
        and isinstance(e.content, dict)
        and e.content.get("reflection_outcome") == "failed"
    ]
    assert len(reject_events) == 1, "the first draft must be rejected"
    assert captured_persist == [("final", _DRAFT, True)], "the approved refined draft must be persisted"
    assert run_state.turn_state.completed is True
    assert run_state.turn_budget.base_max_turns == 1
    assert run_state.turn_budget.reflection_extensions_granted == 1
    assert run_state.turn_budget.effective_max_turns == 2, "one refine slot must be granted back"


@pytest.mark.asyncio
async def test_reflection_turn_extension_is_bounded_by_max_attempts(monkeypatch, captured_persist):
    """#6: a judge that always rejects cannot uncap the run — extensions are
    bounded by ``max_reflection_attempts`` and the run still terminates."""
    agent = Agent(name="ReflectAgent", enable_reflection=True, max_turns=1)
    context = _context()
    run_state = _run_state(max_turns=1, max_reflection_attempts=2)

    async def _unexpected_forced_final(self, **_kwargs):  # noqa: ANN001
        raise AssertionError("the bounded run must terminate by completion, not a forced-final wrap-up")
        yield None

    async def _noop_dispatch(self, **_kwargs):  # noqa: ANN001
        if False:
            yield None

    monkeypatch.setattr(Agent, "_process_chat_turn", _content_turn(_DRAFT))
    monkeypatch.setattr(Agent, "reflect", _scripted_reflect([("failed", "no"), ("failed", "still no")]))
    monkeypatch.setattr(Agent, "_dispatch_tool_calls", _noop_dispatch)
    monkeypatch.setattr(Agent, "_run_forced_final_turn", _unexpected_forced_final)

    events = [event async for event in agent._run_turn_loop(context=context, run_state=run_state)]

    # Two rejects exhaust ``max_reflection_attempts`` (the judge fires exactly
    # twice), and each grants exactly one budget slot back — so the extension is
    # bounded at ``max_reflection_attempts`` and cannot uncap the run. After the
    # second reject the gate stops reflecting; the third turn's draft is accepted
    # without a judge round-trip and the run terminates by completion.
    assert run_state.turn_state.reflection_attempts == 2
    assert run_state.turn_budget.reflection_extensions_granted == 2
    assert run_state.turn_budget.effective_max_turns == 1 + run_state.turn_budget.reflection_extensions_granted
    assert run_state.turn_state.completed is True
    assert captured_persist == [("final", _DRAFT, False)]
    assert [
        e
        for e in events
        if e.type == EventType.REFINEMENT
        and isinstance(e.content, dict)
        and e.content.get("reflection_outcome") == "failed"
    ], "both rejects must have surfaced refinement events"


@pytest.mark.asyncio
async def test_short_turn_still_runs_reflection_judge(monkeypatch, captured_persist):
    agent = Agent(name="ReflectAgent", enable_reflection=True, max_turns=3)
    context = _context()
    run_state = _run_state(max_turns=3, max_reflection_attempts=3)

    reflected = {"n": 0}

    async def _reflect(self, response, original_query, conversation_history=None, *, call_id=None, **_kwargs):  # noqa: ANN001, ARG001
        reflected["n"] += 1
        yield Event.end(call_id=call_id, result={"outcome": "passed", "critique": ""}, seq=1)

    async def _noop_dispatch(self, **_kwargs):  # noqa: ANN001
        if False:
            yield None

    monkeypatch.setattr(Agent, "_process_chat_turn", _content_turn("Hi there!"))
    monkeypatch.setattr(Agent, "reflect", _reflect)
    monkeypatch.setattr(Agent, "_dispatch_tool_calls", _noop_dispatch)

    [event async for event in agent._run_turn_loop(context=context, run_state=run_state)]

    assert reflected["n"] == 1
    assert captured_persist == [("final", "Hi there!", True)]
    assert run_state.turn_state.reflection_attempts == 1
    assert run_state.turn_state.completed is True


@pytest.mark.asyncio
async def test_missing_reflection_tool_records_errored_outcome_and_approves_draft(monkeypatch, captured_persist):
    agent = Agent(name="ReflectAgent", enable_reflection=True, max_turns=3)
    context = _context()
    run_state = _run_state(max_turns=3, max_reflection_attempts=3)

    async def _missing_reflect(self, *args, **kwargs):  # noqa: ANN001, ARG001
        raise ValueError("Reflection tool not found")
        yield None

    async def _noop_dispatch(self, **_kwargs):  # noqa: ANN001
        if False:
            yield None

    monkeypatch.setattr(Agent, "_process_chat_turn", _content_turn(_DRAFT))
    monkeypatch.setattr(Agent, "reflect", _missing_reflect)
    monkeypatch.setattr(Agent, "_dispatch_tool_calls", _noop_dispatch)

    events = [event async for event in agent._run_turn_loop(context=context, run_state=run_state)]

    assert [
        e
        for e in events
        if e.type == EventType.REFINEMENT
        and isinstance(e.content, dict)
        and e.content.get("reflection_outcome") == "failed"
    ] == []
    assert captured_persist == [("final", _DRAFT, True)]
    assert run_state.reflection_history[0]["outcome"] == "errored"
    assert run_state.turn_state.completed is True
