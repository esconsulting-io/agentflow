"""Server-side nudge when a plan goes stale.

Progress discipline is otherwise prompt-only (tool_guidance rule 9) and decays
over long sessions: the agent keeps calling other tools while the plan's steps
sit ``in_progress``/``pending`` and the sidebar reads as a hung task. The turn
loop counts non-plan tool iterations since the last ``planning``/``update_plan``
call and, once they cross ``_PLAN_STALENESS_TURN_THRESHOLD``, appends a
``<system_reminders>`` continuation to the in-memory history — exactly how #736
delivers mid-turn artifact edits. A parallel check on the completion seam grants
one more turn when the final answer would leave a step ``in_progress``.

These tests stub the LLM turn loop (mirroring ``test_root_artifact_edit_delivery``)
and the authoritative plan read (``latest_plan_steps``). The two seams
are exercised separately: top-of-turn tests use ``pending``-only plans (no
``in_progress`` step, so the completion seam stays out of the way) and completion
tests use ``in_progress`` plans.
"""

from types import SimpleNamespace

import pytest

from framework.agents._models import (
    ChatTurnResult,
    LLMCallOverrides,
    RuntimeContextInvariants,
    TurnOutcome,
    TurnState,
    _PlanStalenessTracker,
    _RunState,
)
from framework.agents.agent import (
    _PLAN_STALENESS_TURN_THRESHOLD,
    Agent,
    _plan_completion_reminder,
    _plan_staleness_reminder,
)
from framework.agents.hydration_retention import INJECTED_CONTINUATION_KEY
from framework.execution.runtime_context import RuntimeContext
from framework.models.executable import ExecutionContext
from tools.internal.plan_contract import DraftPlanStep

pytestmark = pytest.mark.unit


def _root_context() -> ExecutionContext:
    return ExecutionContext(
        call_id="root_call_1",
        parent_call_id=None,
        root_call_id="root_call_1",
        conversation_id="conv_1",
        conversation_history=[],
    )


def _sub_agent_context() -> ExecutionContext:
    return ExecutionContext(
        call_id="sub_call_1",
        parent_call_id="parent_call_1",
        root_call_id="root_1",
        conversation_id="conv_1",
        conversation_history=[],
    )


def _run_state(*, max_turns: int = 20) -> _RunState:
    return _RunState(
        request_context=RuntimeContext(memory_enabled=True),
        response_chain=SimpleNamespace(),
        executor=SimpleNamespace(),
        params=LLMCallOverrides(),
        system_messages=[],
        tools=[],
        injection_invariants=RuntimeContextInvariants(),
        max_turns=max_turns,
        max_reflection_attempts=0,
        effective_reflection=False,
        original_user_content="original task",
        reflection_history=[],
        turn_state=TurnState(),
        llmobs_handle=None,
        execution_start=0.0,
    )


def _steps(*statuses: str) -> list[DraftPlanStep]:
    return [
        DraftPlanStep(id=f"step_{i + 1}", content=f"do {i + 1}", status=status, order=i)
        for i, status in enumerate(statuses)
    ]


def _stale_reminders(context: ExecutionContext) -> list[dict[str, object]]:
    return [
        m
        for m in context.conversation_history
        if m.get(INJECTED_CONTINUATION_KEY) and "no plan update across" in str(m.get("content", ""))
    ]


def _completion_reminders(context: ExecutionContext) -> list[dict[str, object]]:
    return [
        m
        for m in context.conversation_history
        if m.get(INJECTED_CONTINUATION_KEY) and "about to finish" in str(m.get("content", ""))
    ]


def _tool_call(name: str) -> dict[str, object]:
    return {"id": f"call_{name}", "type": "function", "function": {"name": name, "arguments": "{}"}}


def _tool_turn(*tool_names: str) -> ChatTurnResult:
    return ChatTurnResult(
        content="",
        tool_calls=[_tool_call(n) for n in tool_names],
        reasoning="",
        content_start_seq=1,
        reasoning_start_seq=None,
    )


def _final_turn() -> ChatTurnResult:
    return ChatTurnResult(
        content="All done.",
        tool_calls=[],
        reasoning="",
        content_start_seq=1,
        reasoning_start_seq=None,
    )


async def _noop_dispatch(self, *, context, run_state, turn_result, buffered_events):  # noqa: ANN001, ARG001
    # Mirror the real dispatch's plan-staleness bookkeeping without running tools.
    tool_names = [c["function"]["name"] for c in turn_result.tool_calls]
    ran_plan_tool = any(n in {"planning", "update_plan"} for n in tool_names)
    run_state.plan_staleness.record_tool_batch(
        ran_plan_tool=ran_plan_tool,
        ran_other_tool=bool(tool_names) and not ran_plan_tool,
    )
    return
    yield  # pragma: no cover — makes this an async generator


async def _fake_persist_final(self, *, context, turn_result, **_kwargs):  # noqa: ANN001
    context.conversation_history.append({"role": "assistant", "content": turn_result.content})


def _chat_from(turn_results: list[ChatTurnResult]):
    async def _fake_process_chat_turn(self, context, **_kwargs):  # noqa: ANN001, ARG001
        yield None, turn_results.pop(0)

    return _fake_process_chat_turn


def _install_stubs(monkeypatch, *, turns, latest):
    monkeypatch.setattr("tools.internal.planning.latest_plan_steps", latest)
    monkeypatch.setattr(Agent, "_process_chat_turn", _chat_from(turns))
    monkeypatch.setattr(Agent, "_dispatch_tool_calls", _noop_dispatch)
    monkeypatch.setattr(Agent, "_persist_final_assistant_turn", _fake_persist_final)


async def _run_loop(agent, context, run_state) -> None:
    async for _event in agent._run_turn_loop(context=context, run_state=run_state):
        pass


async def _run_one_turn(agent, context, run_state) -> list[TurnOutcome]:
    outcomes = []
    async for _event, outcome in agent._run_turn(
        context=context,
        run_state=run_state,
        conversation_part_ids_appended_as_continuations=set(),
    ):
        if outcome is not None:
            outcomes.append(outcome)
    return outcomes


# --- pure helpers -----------------------------------------------------------


def test_tracker_counts_other_tools_and_resets_on_plan_tool():
    tracker = _PlanStalenessTracker()
    tracker.record_tool_batch(ran_plan_tool=False, ran_other_tool=True)
    tracker.record_tool_batch(ran_plan_tool=False, ran_other_tool=True)
    assert tracker.iterations_since_plan_tool == 2
    assert tracker.tool_activity_seen is True

    tracker.stale_checked_since_plan_tool = True
    tracker.completion_checked_since_plan_tool = True
    tracker.record_tool_batch(ran_plan_tool=True, ran_other_tool=False)
    assert tracker.iterations_since_plan_tool == 0
    assert tracker.stale_checked_since_plan_tool is False
    assert tracker.completion_checked_since_plan_tool is False
    # Activity is sticky — a plan tool still counts as activity.
    assert tracker.tool_activity_seen is True


def test_tracker_ignores_toolless_turns():
    tracker = _PlanStalenessTracker()
    tracker.record_tool_batch(ran_plan_tool=False, ran_other_tool=False)
    assert tracker.iterations_since_plan_tool == 0
    assert tracker.tool_activity_seen is False


def test_staleness_reminder_lists_in_progress_and_pending_step_ids():
    reminder = _plan_staleness_reminder(_steps("in_progress", "pending", "pending"), iterations=3)
    assert reminder is not None
    assert "step_1 in_progress" in reminder
    assert "steps step_2, step_3 pending" in reminder
    assert "no plan update across 3 turns" in reminder


def test_staleness_reminder_none_when_nothing_actionable():
    assert _plan_staleness_reminder(_steps("completed", "completed"), iterations=5) is None


def test_completion_reminder_lists_in_progress_ids():
    assert "step_2 still marked in_progress" in _plan_completion_reminder(["step_2"])


# --- top-of-turn nudge (pending-only plans; completion seam inert) ----------


@pytest.mark.asyncio
async def test_stale_plan_nudged_once_after_threshold_non_plan_turns(monkeypatch):
    """(a) N non-plan tool iterations with an active plan → stale reminder in the
    next call's history, exactly once."""
    agent = Agent(name="MainAgent", llm_service=SimpleNamespace(), max_turns=20)
    context = _root_context()
    run_state = _run_state()
    query_calls: list[str] = []

    async def _latest(conversation_id):
        query_calls.append(conversation_id)
        return _steps("pending", "pending")

    turns = [_tool_turn("search") for _ in range(_PLAN_STALENESS_TURN_THRESHOLD)] + [_final_turn()]
    _install_stubs(monkeypatch, turns=turns, latest=_latest)

    await _run_loop(agent, context, run_state)

    stale = _stale_reminders(context)
    assert len(stale) == 1
    assert "steps step_1, step_2 pending" in str(stale[0]["content"])
    # The nudge lands before the final answer that follows it.
    assert context.conversation_history.index(stale[0]) < len(context.conversation_history) - 1
    # Two reads across the whole run — one per seam (top-of-turn stale check,
    # completion check), never per turn.
    assert len(query_calls) == 2


@pytest.mark.asyncio
async def test_disciplined_run_never_nudges(monkeypatch):
    """(b) An update_plan every turn keeps the counter reset → no stale reminder."""
    agent = Agent(name="MainAgent", llm_service=SimpleNamespace(), max_turns=20)
    context = _root_context()
    run_state = _run_state()
    query_calls: list[str] = []

    async def _latest(conversation_id):
        query_calls.append(conversation_id)
        return _steps("completed", "completed")

    turns = [_tool_turn("search", "update_plan") for _ in range(5)] + [_final_turn()]
    _install_stubs(monkeypatch, turns=turns, latest=_latest)

    await _run_loop(agent, context, run_state)

    assert _stale_reminders(context) == []
    assert _completion_reminders(context) == []
    # Counter is reset every turn, so the top-of-turn seam never queries; only
    # the single completion check runs.
    assert len(query_calls) == 1


@pytest.mark.asyncio
async def test_nudge_refires_after_update_then_stale_again(monkeypatch):
    """(c) Nudge, then update_plan resets the stretch, then another stale stretch
    → a second stale reminder."""
    agent = Agent(name="MainAgent", llm_service=SimpleNamespace(), max_turns=30)
    context = _root_context()
    run_state = _run_state(max_turns=30)

    async def _latest(conversation_id):  # noqa: ARG001
        return _steps("pending", "pending")

    turns = (
        [_tool_turn("search") for _ in range(_PLAN_STALENESS_TURN_THRESHOLD)]
        + [_tool_turn("update_plan")]
        + [_tool_turn("search") for _ in range(_PLAN_STALENESS_TURN_THRESHOLD)]
        + [_final_turn()]
    )
    _install_stubs(monkeypatch, turns=turns, latest=_latest)

    await _run_loop(agent, context, run_state)

    assert len(_stale_reminders(context)) == 2


@pytest.mark.asyncio
async def test_no_active_plan_never_nudges(monkeypatch):
    """(e) No active plan → the read returns None and nothing is injected."""
    agent = Agent(name="MainAgent", llm_service=SimpleNamespace(), max_turns=20)
    context = _root_context()
    run_state = _run_state()

    async def _latest(conversation_id):  # noqa: ARG001
        return None

    turns = [_tool_turn("search") for _ in range(_PLAN_STALENESS_TURN_THRESHOLD)] + [_final_turn()]
    _install_stubs(monkeypatch, turns=turns, latest=_latest)

    await _run_loop(agent, context, run_state)

    assert _stale_reminders(context) == []
    assert _completion_reminders(context) == []


@pytest.mark.asyncio
async def test_top_of_turn_read_failure_fails_the_turn(monkeypatch):
    """A failed plan read is not swallowed: the turn fails with the read error."""
    agent = Agent(name="MainAgent", llm_service=SimpleNamespace(), max_turns=20)
    context = _root_context()
    run_state = _run_state()
    run_state.plan_staleness.iterations_since_plan_tool = _PLAN_STALENESS_TURN_THRESHOLD

    async def _latest(conversation_id):  # noqa: ARG001
        raise RuntimeError("database unavailable")

    _install_stubs(monkeypatch, turns=[_final_turn()], latest=_latest)

    with pytest.raises(RuntimeError, match="database unavailable"):
        await _run_one_turn(agent, context, run_state)

    assert _stale_reminders(context) == []


@pytest.mark.asyncio
async def test_sub_agent_scope_never_reads_plan(monkeypatch):
    """The nudge is root-only: a sub-agent turn must never read the plan."""
    agent = Agent(name="MainAgent", llm_service=SimpleNamespace(), max_turns=20)
    context = _sub_agent_context()
    run_state = _run_state()
    run_state.plan_staleness.iterations_since_plan_tool = _PLAN_STALENESS_TURN_THRESHOLD
    run_state.plan_staleness.tool_activity_seen = True

    async def _latest(conversation_id):  # noqa: ARG001
        raise AssertionError("sub-agent scope must not read the plan")

    async def _get_pending_injections(**_kwargs):
        return []

    _install_stubs(monkeypatch, turns=[_final_turn()], latest=_latest)
    monkeypatch.setattr(
        "framework.agents.agent.ConversationService.get_pending_injections",
        _get_pending_injections,
    )

    outcomes = await _run_one_turn(agent, context, run_state)

    assert outcomes == [TurnOutcome.COMPLETED]
    assert _stale_reminders(context) == []
    assert _completion_reminders(context) == []


# --- completion seam (in_progress plans) ------------------------------------


@pytest.mark.asyncio
async def test_completion_with_in_progress_step_grants_one_more_turn_then_completes(monkeypatch):
    """(d) Completion while a step is in_progress → one nudge + one extra turn;
    if the model still does not update, complete anyway (no loop)."""
    agent = Agent(name="MainAgent", llm_service=SimpleNamespace(), max_turns=1)
    context = _root_context()
    run_state = _run_state(max_turns=1)
    run_state.plan_staleness.tool_activity_seen = True

    async def _latest(conversation_id):  # noqa: ARG001
        return _steps("completed", "in_progress")

    async def _unexpected_forced_final(self, **_kwargs):  # noqa: ANN001
        raise AssertionError("the granted turn should complete normally, not force a final turn")
        yield None  # pragma: no cover

    _install_stubs(monkeypatch, turns=[_final_turn(), _final_turn()], latest=_latest)
    monkeypatch.setattr(Agent, "_run_forced_final_turn", _unexpected_forced_final)

    await _run_loop(agent, context, run_state)

    completion = _completion_reminders(context)
    assert len(completion) == 1
    assert "step_2 still marked in_progress" in str(completion[0]["content"])
    assert run_state.turn_state.completed is True
    assert run_state.turn_budget.completion_continuation_rechecks == 1


@pytest.mark.asyncio
async def test_completion_with_all_steps_done_completes_immediately(monkeypatch):
    """No in_progress step at completion → complete without a nudge or extra turn."""
    agent = Agent(name="MainAgent", llm_service=SimpleNamespace(), max_turns=1)
    context = _root_context()
    run_state = _run_state(max_turns=1)
    run_state.plan_staleness.tool_activity_seen = True

    async def _latest(conversation_id):  # noqa: ARG001
        return _steps("completed", "completed")

    _install_stubs(monkeypatch, turns=[_final_turn()], latest=_latest)

    await _run_loop(agent, context, run_state)

    assert _completion_reminders(context) == []
    assert run_state.turn_budget.completion_continuation_rechecks == 0
    assert run_state.turn_state.completed is True


@pytest.mark.asyncio
async def test_real_dispatch_updates_tracker():
    """The real ``_dispatch_tool_calls`` feeds the tracker (guards against the
    stub mirror drifting from production wiring)."""
    agent = Agent(name="MainAgent", llm_service=SimpleNamespace(), max_turns=5)
    context = _root_context()
    run_state = _run_state()

    class _EmptyExecutor:
        async def execute(self, **_kwargs):
            return
            yield  # pragma: no cover — async generator

    run_state.executor = _EmptyExecutor()

    async def _drain(turn_result):
        async for _event in agent._dispatch_tool_calls(
            context=context, run_state=run_state, turn_result=turn_result, buffered_events=[]
        ):
            pass

    await _drain(_tool_turn("search"))
    await _drain(_tool_turn("search"))
    assert run_state.plan_staleness.iterations_since_plan_tool == 2
    assert run_state.plan_staleness.tool_activity_seen is True

    await _drain(_tool_turn("update_plan"))
    assert run_state.plan_staleness.iterations_since_plan_tool == 0


@pytest.mark.asyncio
async def test_pure_chat_completion_never_reads_plan(monkeypatch):
    """A turn with no tool activity cannot have left a step mid-flight, so the
    completion seam skips the plan read entirely."""
    agent = Agent(name="MainAgent", llm_service=SimpleNamespace(), max_turns=1)
    context = _root_context()
    run_state = _run_state(max_turns=1)

    async def _latest(conversation_id):  # noqa: ARG001
        raise AssertionError("pure-chat completion must not read the plan")

    _install_stubs(monkeypatch, turns=[_final_turn()], latest=_latest)

    await _run_loop(agent, context, run_state)

    assert _completion_reminders(context) == []
    assert run_state.turn_state.completed is True
