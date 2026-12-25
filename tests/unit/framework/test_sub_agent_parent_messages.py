from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agentflow_core.agents._models import ChatTurnResult, RuntimeContextInvariants, TurnOutcome, TurnState, _RunState
from agentflow_core.agents.agent import Agent
from agentflow_core.agents.sub_agent import SubAgent
from agentflow_core.context.message_roles import INJECTED_CONTINUATION_KEY
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.model_requests.message_seq import message_seq, strip_seq_keys
from agentflow_core.models.call_overrides import LLMCallOverrides
from agentflow_core.models.executable import EventType, ExecutionContext
from tests.fixtures.turn_steps import ScriptedTurnSteps, answering


def _sub_agent_context() -> ExecutionContext:
    return ExecutionContext(
        call_id="sub_call_1",
        parent_call_id="parent_call_1",
        root_call_id="root_1",
        conversation_id="conv_1",
        conversation_history=[],
    )


def _run_state(*, max_turns: int = 3, response_format: dict | None = None) -> _RunState:
    return _RunState(
        request_context=RuntimeContext(memory_enabled=True),
        executor=SimpleNamespace(),
        params=LLMCallOverrides(response_format=response_format),
        system_messages=[],
        tools=[],
        injection_invariants=RuntimeContextInvariants(),
        max_turns=max_turns,
        turn_state=TurnState(),
        llmobs_handle=None,
        execution_start=0.0,
    )


_PARENT_MESSAGE_STARTED_AT = datetime(2026, 8, 23, 17, 4, 5, tzinfo=timezone.utc)
# A persisted injection row carries ``started_at``, so it replays as an
# anchored user-role message exactly like any other replayed user turn.
_PARENT_MESSAGE_ANCHOR = '<turn_context>\n<sent_at utc="2026-08-23T17:04:05+00:00"/>\n</turn_context>\n\n'


def _injected_parent_message() -> SimpleNamespace:
    return SimpleNamespace(
        id="inject_1",
        part_type="user",
        seq=10,
        content="Can you give me a progress update?",
        extra_metadata={"continue_after_reply": True},
        started_at=_PARENT_MESSAGE_STARTED_AT,
    )


@pytest.fixture(autouse=True)
def reserved_seq_blocks(monkeypatch):
    blocks: list[tuple[str, int | None, int]] = []

    async def _reserve_conversation_part_seq_block(conversation_id: str, block_size: int | None = None) -> int:
        start = 1000 + len(blocks) * 100
        blocks.append((conversation_id, block_size, start))
        return start

    monkeypatch.setattr(
        "agentflow_core.conversation_part_store.reserve_conversation_part_seq_block",
        _reserve_conversation_part_seq_block,
    )
    return blocks


async def _collect_outcomes(
    sub_agent: Agent, context: ExecutionContext, run_state: _RunState, appended_part_ids: set[str]
):
    outcomes = []
    async for _event, outcome in sub_agent._run_turn(
        context=context,
        run_state=run_state,
        conversation_part_ids_appended_as_continuations=appended_part_ids,
    ):
        if outcome is not None:
            outcomes.append(outcome)
    return outcomes


async def _collect_events_and_outcomes(
    sub_agent: SubAgent,
    context: ExecutionContext,
    run_state: _RunState,
    appended_part_ids: set[str],
):
    events = []
    outcomes = []
    async for event, outcome in sub_agent._run_turn(
        context=context,
        run_state=run_state,
        conversation_part_ids_appended_as_continuations=appended_part_ids,
    ):
        if event is not None:
            events.append(event)
        if outcome is not None:
            outcomes.append(outcome)
    return events, outcomes


async def test_initial_pending_injection_check_can_be_skipped_when_dispatcher_knows_empty(monkeypatch):
    steps = ScriptedTurnSteps(model_turn=answering("Task complete."))
    sub_agent = SubAgent(name="ChildAgent", llm_service=SimpleNamespace(), max_turns=3, turn_steps=steps)
    context = _sub_agent_context()
    run_state = _run_state()
    run_state.skip_initial_pending_injection_check = True

    async def _get_pending_conversation_inputs(**_kwargs):
        raise AssertionError("initial pending-injection DB query should be skipped")

    monkeypatch.setattr(
        "agentflow_core.agents.agent.ConversationService.get_pending_conversation_inputs",
        _get_pending_conversation_inputs,
    )

    outcomes = await _collect_outcomes(sub_agent, context, run_state, appended_part_ids=set())

    assert outcomes == [TurnOutcome.COMPLETED]
    assert context.get_custom_metrics()["pending_injections_initial_skip"] is True


async def test_blocking_sub_agent_never_polls_pending_injections(monkeypatch):
    """A blocking sub-agent skips the per-turn injection SELECT on every turn.

    Unlike ``skip_initial_pending_injection_check`` (turn-1 only), a blocking
    child can never be a target of ``message_sub_agent`` — the parent is
    suspended awaiting it — so the poll is skipped on later turns too.
    """
    steps = ScriptedTurnSteps(model_turn=answering("Task complete."))
    sub_agent = SubAgent(name="ChildAgent", llm_service=SimpleNamespace(), max_turns=3, turn_steps=steps)
    context = _sub_agent_context()
    run_state = _run_state()
    run_state.is_blocking_sub_agent = True
    # Past turn 1, so the turn-1-only initial-skip path does not apply: only the
    # blocking gate can suppress the query here.
    run_state.turn_state.turn = 1

    async def _get_pending_conversation_inputs(**_kwargs):
        raise AssertionError("blocking sub-agent must not query pending injections")

    monkeypatch.setattr(
        "agentflow_core.agents.agent.ConversationService.get_pending_conversation_inputs",
        _get_pending_conversation_inputs,
    )

    outcomes = await _collect_outcomes(sub_agent, context, run_state, appended_part_ids=set())

    assert outcomes == [TurnOutcome.COMPLETED]
    assert context.get_custom_metrics()["pending_injections_blocking_skip"] is True


async def test_non_blocking_sub_agent_polls_pending_injections(monkeypatch):
    """A non-blocking (background) sub-agent still polls injections each turn."""
    steps = ScriptedTurnSteps(model_turn=answering("Task complete."))
    sub_agent = SubAgent(name="ChildAgent", llm_service=SimpleNamespace(), max_turns=3, turn_steps=steps)
    context = _sub_agent_context()
    run_state = _run_state()
    assert run_state.is_blocking_sub_agent is False
    polled = False

    async def _get_pending_conversation_inputs(**_kwargs):
        nonlocal polled
        polled = True
        return []

    monkeypatch.setattr(
        "agentflow_core.agents.agent.ConversationService.get_pending_conversation_inputs",
        _get_pending_conversation_inputs,
    )

    outcomes = await _collect_outcomes(sub_agent, context, run_state, appended_part_ids=set())

    assert outcomes == [TurnOutcome.COMPLETED]
    assert polled is True
    assert "pending_injections_blocking_skip" not in context.get_custom_metrics()


async def test_final_response_is_trace_phased(monkeypatch):
    steps = ScriptedTurnSteps(model_turn=answering("Task complete.", reasoning="looked up task state"))
    sub_agent = SubAgent(name="ChildAgent", llm_service=SimpleNamespace(), max_turns=3, turn_steps=steps)
    context = _sub_agent_context()
    context.persist_trace_phases = True
    run_state = _run_state()

    async def _get_pending_conversation_inputs(**_kwargs):
        return []

    monkeypatch.setattr(
        "agentflow_core.agents.agent.ConversationService.get_pending_conversation_inputs",
        _get_pending_conversation_inputs,
    )

    events, outcomes = await _collect_events_and_outcomes(sub_agent, context, run_state, appended_part_ids=set())
    phase_starts = [
        event.content["name"]
        for event in events
        if event.type == EventType.START and isinstance(event.content, dict) and event.content.get("role") == "phase"
    ]

    assert outcomes == [TurnOutcome.COMPLETED]
    assert "persist_final_response" in phase_starts


async def _empty_answer(request):  # noqa: ANN001, ANN202
    yield (
        None,
        ChatTurnResult(
            content="",
            tool_calls=[],
            reasoning="reasoned but produced no answer",
            content_start_seq=None,
            reasoning_start_seq=request.context.next_seq(),
        ),
    )


async def test_empty_response_retry_backoff_is_trace_phased(monkeypatch):
    steps = ScriptedTurnSteps(model_turn=_empty_answer)
    sub_agent = SubAgent(name="ChildAgent", llm_service=SimpleNamespace(), max_turns=3, turn_steps=steps)
    context = _sub_agent_context()
    context.persist_trace_phases = True
    run_state = _run_state()
    sleep = AsyncMock()

    async def _get_pending_conversation_inputs(**_kwargs):
        return []

    monkeypatch.setattr(
        "agentflow_core.agents.agent.ConversationService.get_pending_conversation_inputs",
        _get_pending_conversation_inputs,
    )
    monkeypatch.setattr("agentflow_core.agents.agent.asyncio.sleep", sleep)

    events, outcomes = await _collect_events_and_outcomes(sub_agent, context, run_state, appended_part_ids=set())
    phase_starts = [
        event.content["name"]
        for event in events
        if event.type == EventType.START and isinstance(event.content, dict) and event.content.get("role") == "phase"
    ]

    assert outcomes == [TurnOutcome.CONTINUE]
    assert "empty_response_retry" in phase_starts
    sleep.assert_awaited_once_with(0.25)


@pytest.mark.asyncio
async def test_parent_message_reply_finishes_an_ordinary_turn(monkeypatch):
    """A parent message does not impose a special reply-then-continue policy."""
    steps = ScriptedTurnSteps(model_turn=answering("I have finished source review and am checking the account notes."))
    sub_agent = SubAgent(name="ChildAgent", llm_service=SimpleNamespace(), max_turns=3, turn_steps=steps)
    context = _sub_agent_context()
    run_state = _run_state()
    injected_part = _injected_parent_message()

    async def _get_pending_conversation_inputs(**_kwargs):
        return [injected_part]

    monkeypatch.setattr(
        "agentflow_core.agents.agent.ConversationService.get_pending_conversation_inputs",
        _get_pending_conversation_inputs,
    )

    outcomes = await _collect_outcomes(sub_agent, context, run_state, appended_part_ids=set())

    assert outcomes == [TurnOutcome.COMPLETED]
    assert steps.final_phases == ["final"]
    assert run_state.turn_state.continue_after_parent_message_reply is False
    # The injected parent message carries its source row seq under ``_seq`` and
    # the parent-agent continuation marker; the assistant reply is a fresh turn
    # with neither seq nor marker. ``strip_seq_keys`` drops only ``_seq``.
    assert strip_seq_keys(context.conversation_history[-2:]) == [
        {
            "role": "user",
            "content": _PARENT_MESSAGE_ANCHOR + "Can you give me a progress update?",
            INJECTED_CONTINUATION_KEY: True,
        },
        {"role": "assistant", "content": "I have finished source review and am checking the account notes."},
    ]
    assert message_seq(context.conversation_history[-2]) == 10
    assert message_seq(context.conversation_history[-1]) is None


@pytest.mark.asyncio
async def test_parent_message_reply_uses_the_normal_response_format(monkeypatch):
    steps = ScriptedTurnSteps(model_turn=answering('{"answer":"The delegated task is ready."}'))
    sub_agent = SubAgent(name="ChildAgent", llm_service=SimpleNamespace(), max_turns=3, turn_steps=steps)
    context = _sub_agent_context()
    response_format = {
        "type": "json_schema",
        "json_schema": {
            "name": "final_result",
            "strict": True,
            "schema": {
                "type": "object",
                "properties": {"answer": {"type": "string"}},
                "required": ["answer"],
                "additionalProperties": False,
            },
        },
    }
    run_state = _run_state(response_format=response_format)
    injected_part = _injected_parent_message()

    async def _get_pending_conversation_inputs(**_kwargs):
        return [injected_part]

    monkeypatch.setattr(
        "agentflow_core.agents.agent.ConversationService.get_pending_conversation_inputs",
        _get_pending_conversation_inputs,
    )

    events, outcomes = await _collect_events_and_outcomes(sub_agent, context, run_state, appended_part_ids=set())

    assert outcomes == [TurnOutcome.COMPLETED]
    assert [request.params.response_format for request in steps.model_requests if request.params] == [response_format]
    assert any(event.type == EventType.DELTA for event in events)


async def test_pending_injection_failure_prevents_a_model_call_and_completion(monkeypatch):
    steps = ScriptedTurnSteps(model_turn=answering("unreachable"))
    sub_agent = SubAgent(name="ChildAgent", llm_service=SimpleNamespace(), max_turns=3, turn_steps=steps)
    context = _sub_agent_context()
    run_state = _run_state()
    monkeypatch.setattr(
        "agentflow_core.agents.agent.ConversationService.get_pending_conversation_inputs",
        AsyncMock(side_effect=RuntimeError("database unavailable")),
    )
    events = []
    with pytest.raises(RuntimeError, match="database unavailable"):
        async for event, _ in sub_agent._run_turn(
            context=context, run_state=run_state, conversation_part_ids_appended_as_continuations=set()
        ):
            if event is not None:
                events.append(event)
    assert steps.model_requests == []
    assert run_state.turn_state.completed is False
    phase_ends = [
        event
        for event in events
        if event.type == EventType.END
        and event.metadata is not None
        and event.metadata.additional_data.get("phase_name") == "check_pending_inputs"
    ]
    assert len(phase_ends) == 1
    assert phase_ends[0].content["success"] is False
    assert phase_ends[0].content["error_type"] == "RuntimeError"


async def test_legacy_injection_without_continue_flag_completes_normally(monkeypatch):
    """Injections that omit ``continue_after_reply`` must not flip on continue behavior.

    Regression for the bug where the metadata default was True — every legacy
    or non-message injection would have permanently flagged the sub-agent as
    "expecting parent reply" and prevented normal task completion.
    """
    steps = ScriptedTurnSteps(model_turn=answering("Task complete."))
    sub_agent = SubAgent(name="ChildAgent", llm_service=SimpleNamespace(), max_turns=3, turn_steps=steps)
    context = _sub_agent_context()
    run_state = _run_state()
    legacy_part = SimpleNamespace(
        id="legacy_inject",
        part_type="user",
        seq=20,
        content="Here is some additional context for you.",
        # Note: no ``continue_after_reply`` key — represents legacy/auxiliary injections.
        extra_metadata={"source": "system"},
        started_at=datetime(2026, 8, 23, 17, 5, 5, tzinfo=timezone.utc),
    )

    async def _get_pending_conversation_inputs(**_kwargs):
        return [legacy_part]

    monkeypatch.setattr(
        "agentflow_core.agents.agent.ConversationService.get_pending_conversation_inputs",
        _get_pending_conversation_inputs,
    )

    outcomes = await _collect_outcomes(sub_agent, context, run_state, appended_part_ids=set())

    # Legacy injection lacked the explicit flag, so the sub-agent must complete
    # normally rather than treat its text response as an intermediate turn.
    assert outcomes == [TurnOutcome.COMPLETED]
    assert steps.final_phases == ["final"]
    assert run_state.turn_state.continue_after_parent_message_reply is False


@pytest.mark.asyncio
async def test_completion_seam_consumes_injection_that_landed_during_final_turn(monkeypatch):
    """REGRESSION (TOCTOU drop): a parent message can land via message_sub_agent
    during the child's final turn — after that turn's top-of-turn injection check
    but while the job is still ``processing``. The completion seam re-checks for
    pending injections before the loop exits and takes one more turn to consume
    it (granting a turn extension at the max-turns boundary), so the message is
    never stranded unread."""
    late_part = SimpleNamespace(
        id="inject_late",
        part_type="user",
        seq=30,
        content="One more thing: also flag the renewal date.",
        # No ``continue_after_reply`` — a plain late instruction the child folds in.
        extra_metadata={"injected": True, "message_kind": "parent_agent_message"},
        started_at=datetime(2026, 8, 23, 17, 6, 5, tzinfo=timezone.utc),
    )
    landed = False
    turn_results = [
        ChatTurnResult(
            content="Original task done.",
            tool_calls=[],
            reasoning="",
            content_start_seq=11,
            reasoning_start_seq=None,
        ),
        ChatTurnResult(
            content="Acknowledged — renewal date flagged.",
            tool_calls=[],
            reasoning="",
            content_start_seq=12,
            reasoning_start_seq=None,
        ),
    ]

    async def _get_pending_conversation_inputs(exclude_part_ids=None, **_kwargs):
        # The message lands DURING the first (final) turn: invisible at its
        # top-of-turn check, visible from the completion recheck onward.
        if not landed:
            return []
        excluded = exclude_part_ids or set()
        return [] if late_part.id in excluded else [late_part]

    async def _model_turn(_request):  # noqa: ANN001, ANN202
        nonlocal landed
        result = turn_results.pop(0)
        landed = True
        yield None, result

    steps = ScriptedTurnSteps(model_turn=_model_turn)
    sub_agent = SubAgent(name="ChildAgent", llm_service=SimpleNamespace(), max_turns=1, turn_steps=steps)
    context = _sub_agent_context()
    run_state = _run_state(max_turns=1)

    monkeypatch.setattr(
        "agentflow_core.agents.agent.ConversationService.get_pending_conversation_inputs",
        _get_pending_conversation_inputs,
    )

    async for _event in sub_agent._run_turn_loop(context=context, run_state=run_state):
        pass

    assert steps.final_phases == ["final", "final"]
    # The recheck-granted turn completes normally; it is not the forced wrap-up.
    assert steps.forced_final_requests == []
    assert run_state.turn_budget.base_max_turns == 1
    assert run_state.turn_budget.effective_max_turns == 2
    assert run_state.turn_budget.completion_continuation_rechecks == 1
    assert run_state.turn_budget.completion_continuation_extensions_granted == 1
    assert run_state.turn_state.completed is True
    # The late message was consumed exactly once on the extra turn.
    late_messages = [m for m in context.conversation_history if str(late_part.content) in str(m.get("content"))]
    assert len(late_messages) == 1


@pytest.mark.parametrize("fail_completion_read", [False, True])
async def test_completion_seam_requires_a_successful_empty_inbox_read(monkeypatch, fail_completion_read):
    """The completion recheck must be a no-op when nothing is pending: a normal
    completion exits immediately without burning an extra turn."""
    steps = ScriptedTurnSteps(model_turn=answering("Task complete."))
    sub_agent = SubAgent(name="ChildAgent", llm_service=SimpleNamespace(), max_turns=3, turn_steps=steps)
    context = _sub_agent_context()
    run_state = _run_state()
    poll_calls = 0

    async def _get_pending_conversation_inputs(**_kwargs):
        nonlocal poll_calls
        poll_calls += 1
        if fail_completion_read and poll_calls == 2:
            raise RuntimeError("completion inbox unavailable")
        return []

    monkeypatch.setattr(
        "agentflow_core.agents.agent.ConversationService.get_pending_conversation_inputs",
        _get_pending_conversation_inputs,
    )

    if fail_completion_read:
        with pytest.raises(RuntimeError, match="completion inbox unavailable"):
            async for _event in sub_agent._run_turn_loop(context=context, run_state=run_state):
                pass
        assert run_state.turn_state.completed is False
    else:
        async for _event in sub_agent._run_turn_loop(context=context, run_state=run_state):
            pass
        assert run_state.turn_state.completed is True
    assert run_state.turn_budget.completion_continuation_rechecks == 0
    # One turn-top check + one completion recheck, then exit (no extra turn).
    assert poll_calls == 2
