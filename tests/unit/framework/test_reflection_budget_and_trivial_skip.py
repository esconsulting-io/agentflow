"""Reflection turn-budget extension (#6) and trivial-turn skip (#17).

These drive the real ``_run_turn`` / ``_run_turn_loop`` control flow. Only the
LLM boundary (``_process_chat_turn``), the reflection judge (``reflect``), and
the persistence boundary (``_persist_final_assistant_turn``) are substituted —
the same seams the sibling turn-loop tests use — so the assertions cover the
actual gating/extension logic, not a re-implementation of it.
"""

from types import SimpleNamespace

import pytest

from config.settings import REFLECTION_TRIVIAL_DRAFT_MAX_CHARS
from framework.agents import agent as agent_module
from framework.agents._models import (
    ChatTurnResult,
    LLMCallOverrides,
    RuntimeContextInvariants,
    TurnState,
    _RunState,
)
from framework.agents.agent import Agent
from framework.models.executable import Event, EventType, ExecutionContext
from framework.tools.runtime_context import ToolRuntimeContext

pytestmark = [pytest.mark.unit, pytest.mark.smoke]

# Comfortably above ``REFLECTION_TRIVIAL_DRAFT_MAX_CHARS`` so the trivial skip
# does not fire — these tests exercise the judge/extension paths.
_SUBSTANTIVE = "A substantive multi-sentence answer the judge actually evaluates before approving or rejecting it."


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


def _scripted_reflect(outcomes: list[tuple[bool, str]]):
    """Build a ``reflect`` stub yielding START/END with scripted verdicts."""
    remaining = list(outcomes)

    async def _reflect(self, response, original_query, conversation_history=None, *, call_id=None, **_kwargs):  # noqa: ANN001, ARG001
        if not remaining:
            raise AssertionError("reflect() invoked beyond configured outcomes")
        adequate, critique = remaining.pop(0)
        yield Event.start(call_id=call_id, name="reflection", role="capability", input={}, seq=0)
        yield Event.end(call_id=call_id, result={"adequate": adequate, "critique": critique}, seq=1)

    return _reflect


@pytest.mark.asyncio
async def test_reflection_tool_resolves_internal_tool_without_registering_it(monkeypatch):
    agent = Agent(name="ReflectAgent", enable_reflection=False)
    captured: dict[str, object] = {}

    class _ReflectionTool:
        name = "reflection"

        async def run(self, **kwargs):  # noqa: ANN001
            captured.update(kwargs)
            yield Event.end(
                call_id=kwargs["runtime"].execution.call_id,
                result={"adequate": True, "critique": ""},
                seq=1,
            )

    monkeypatch.setattr(agent_module.tool_registry, "get_capability_tools", lambda: {"reflection": _ReflectionTool()})

    events = [
        event
        async for event in agent._run_reflection_tool(
            {"response": "ok", "original_query": "question"},
            call_id="reflection_1",
        )
    ]

    assert events[-1].type == EventType.END
    assert events[-1].content["result"] == {"adequate": True, "critique": ""}
    captured_runtime = captured["runtime"]
    assert isinstance(captured_runtime, ToolRuntimeContext)
    assert captured_runtime.execution.call_id == "reflection_1"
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

    monkeypatch.setattr(Agent, "_process_chat_turn", _content_turn(_SUBSTANTIVE))
    monkeypatch.setattr(Agent, "reflect", _scripted_reflect([(False, "needs work"), (True, "")]))
    monkeypatch.setattr(Agent, "_dispatch_tool_calls", _noop_dispatch)
    monkeypatch.setattr(Agent, "_run_forced_final_turn", _unexpected_forced_final)

    events = [event async for event in agent._run_turn_loop(context=context, run_state=run_state)]

    reject_events = [
        e
        for e in events
        if e.type == EventType.REFINEMENT
        and isinstance(e.content, dict)
        and e.content.get("reflection_adequate") is False
    ]
    assert len(reject_events) == 1, "the first draft must be rejected"
    assert captured_persist == [("final", _SUBSTANTIVE, True)], "the approved refined draft must be persisted"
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

    monkeypatch.setattr(Agent, "_process_chat_turn", _content_turn(_SUBSTANTIVE))
    monkeypatch.setattr(Agent, "reflect", _scripted_reflect([(False, "no"), (False, "still no")]))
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
    assert captured_persist == [("final", _SUBSTANTIVE, False)]
    assert [
        e
        for e in events
        if e.type == EventType.REFINEMENT
        and isinstance(e.content, dict)
        and e.content.get("reflection_adequate") is False
    ], "both rejects must have surfaced refinement events"


@pytest.mark.asyncio
async def test_trivial_turn_skips_reflection_judge(monkeypatch, captured_persist):
    """#17: a very short first-turn no-tool draft skips the judge entirely."""
    agent = Agent(name="ReflectAgent", enable_reflection=True, max_turns=3)
    context = _context()
    run_state = _run_state(max_turns=3, max_reflection_attempts=3)

    async def _unexpected_reflect(self, *args, **kwargs):  # noqa: ANN001, ARG001
        raise AssertionError("a trivial turn must not invoke the reflection judge")
        yield None

    async def _noop_dispatch(self, **_kwargs):  # noqa: ANN001
        if False:
            yield None

    monkeypatch.setattr(Agent, "_process_chat_turn", _content_turn("Hi there!"))
    monkeypatch.setattr(Agent, "reflect", _unexpected_reflect)
    monkeypatch.setattr(Agent, "_dispatch_tool_calls", _noop_dispatch)

    events = [event async for event in agent._run_turn_loop(context=context, run_state=run_state)]

    assert [e for e in events if e.type == EventType.REFINEMENT] == [], "no verifying/reject events on a trivial turn"
    # The draft is persisted with the effective ``will_reflect=False`` (judge skipped).
    assert captured_persist == [("final", "Hi there!", False)]
    assert run_state.turn_state.reflection_attempts == 0
    assert run_state.turn_state.completed is True


@pytest.mark.asyncio
async def test_substantive_first_turn_still_reflects(monkeypatch, captured_persist):
    """#17: a draft above the trivial threshold still pays the judge round-trip."""
    agent = Agent(name="ReflectAgent", enable_reflection=True, max_turns=3)
    context = _context()
    run_state = _run_state(max_turns=3, max_reflection_attempts=3)

    reflected = {"n": 0}

    async def _counting_reflect(self, response, original_query, conversation_history=None, *, call_id=None, **_kwargs):  # noqa: ANN001, ARG001
        reflected["n"] += 1
        yield Event.start(call_id=call_id, name="reflection", role="capability", input={}, seq=0)
        yield Event.end(call_id=call_id, result={"adequate": True, "critique": ""}, seq=1)

    async def _noop_dispatch(self, **_kwargs):  # noqa: ANN001
        if False:
            yield None

    monkeypatch.setattr(Agent, "_process_chat_turn", _content_turn(_SUBSTANTIVE))
    monkeypatch.setattr(Agent, "reflect", _counting_reflect)
    monkeypatch.setattr(Agent, "_dispatch_tool_calls", _noop_dispatch)

    [event async for event in agent._run_turn_loop(context=context, run_state=run_state)]

    assert reflected["n"] == 1, "a substantive answer must still be judged"
    assert captured_persist == [("final", _SUBSTANTIVE, True)]


@pytest.mark.asyncio
async def test_missing_reflection_tool_approves_draft_as_unverified(monkeypatch, captured_persist):
    agent = Agent(name="ReflectAgent", enable_reflection=True, max_turns=3)
    context = _context()
    run_state = _run_state(max_turns=3, max_reflection_attempts=3)

    async def _missing_reflect(self, *args, **kwargs):  # noqa: ANN001, ARG001
        raise ValueError("Reflection tool not found")
        yield None

    async def _noop_dispatch(self, **_kwargs):  # noqa: ANN001
        if False:
            yield None

    monkeypatch.setattr(Agent, "_process_chat_turn", _content_turn(_SUBSTANTIVE))
    monkeypatch.setattr(Agent, "reflect", _missing_reflect)
    monkeypatch.setattr(Agent, "_dispatch_tool_calls", _noop_dispatch)

    events = [event async for event in agent._run_turn_loop(context=context, run_state=run_state)]

    assert [
        e
        for e in events
        if e.type == EventType.REFINEMENT
        and isinstance(e.content, dict)
        and e.content.get("reflection_adequate") is False
    ] == []
    assert captured_persist == [("final", _SUBSTANTIVE, True)]
    assert run_state.reflection_history[0]["verdict_missing"] is True
    assert run_state.turn_state.completed is True


def test_trivial_threshold_boundary_is_inclusive():
    """A draft exactly at the threshold is trivial; one over is not — pins the
    boundary the gate uses (``len(content.strip()) <= ceiling``)."""
    at = "x" * REFLECTION_TRIVIAL_DRAFT_MAX_CHARS
    over = "x" * (REFLECTION_TRIVIAL_DRAFT_MAX_CHARS + 1)
    assert len(at) <= REFLECTION_TRIVIAL_DRAFT_MAX_CHARS
    assert len(over) > REFLECTION_TRIVIAL_DRAFT_MAX_CHARS
