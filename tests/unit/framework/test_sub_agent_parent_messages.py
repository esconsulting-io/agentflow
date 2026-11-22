from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.agents._models import (
    ChatTurnResult,
    LLMCallOverrides,
    RuntimeContextInvariants,
    TurnOutcome,
    TurnState,
    _RunState,
)
from framework.agents.agent import Agent
from framework.agents.hydration_retention import INJECTED_CONTINUATION_KEY
from framework.agents.message_seq import message_seq, strip_seq_keys
from framework.agents.sub_agent import SubAgent
from framework.execution.runtime_context import RuntimeContext
from framework.models.executable import EventType, ExecutionContext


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
        response_chain=SimpleNamespace(),
        executor=SimpleNamespace(),
        params=LLMCallOverrides(response_format=response_format),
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


_PARENT_MESSAGE_STARTED_AT = datetime(2026, 8, 23, 17, 4, 5, tzinfo=timezone.utc)
# A persisted injection row carries ``started_at``, so it replays as an
# anchored user-role message exactly like any other replayed user turn.
_PARENT_MESSAGE_ANCHOR = '<turn_context>\n<sent_at utc="2026-08-23T17:04:05+00:00"/>\n</turn_context>\n\n'


def _injected_parent_message() -> SimpleNamespace:
    return SimpleNamespace(
        id="inject_1",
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
        "framework.agents.agent.ConversationService.reserve_conversation_part_seq_block",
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


@pytest.mark.asyncio
async def test_initial_pending_injection_check_can_be_skipped_when_dispatcher_knows_empty(monkeypatch):
    sub_agent = SubAgent(name="ChildAgent", llm_service=SimpleNamespace(), max_turns=3)
    context = _sub_agent_context()
    run_state = _run_state()
    run_state.skip_initial_pending_injection_check = True

    async def _get_pending_injections(**_kwargs):
        raise AssertionError("initial pending-injection DB query should be skipped")

    async def _fake_process_chat_turn(self, context, **_kwargs):  # noqa: ANN001, ARG001
        yield (
            None,
            ChatTurnResult(
                content="Task complete.",
                tool_calls=[],
                reasoning="",
                content_start_seq=context.next_seq(),
                reasoning_start_seq=None,
            ),
        )

    async def _fake_persist_final(self, *, context, turn_result, **_kwargs):  # noqa: ANN001
        context.conversation_history.append({"role": "assistant", "content": turn_result.content})

    monkeypatch.setattr(
        "framework.agents.agent.ConversationService.get_pending_injections",
        _get_pending_injections,
    )
    monkeypatch.setattr(Agent, "_process_chat_turn", _fake_process_chat_turn)
    monkeypatch.setattr(Agent, "_persist_final_assistant_turn", _fake_persist_final)

    outcomes = await _collect_outcomes(sub_agent, context, run_state, appended_part_ids=set())

    assert outcomes == [TurnOutcome.COMPLETED]
    assert context.get_custom_metrics()["pending_injections_initial_skip"] is True


@pytest.mark.asyncio
async def test_blocking_sub_agent_never_polls_pending_injections(monkeypatch):
    """A blocking sub-agent skips the per-turn injection SELECT on every turn.

    Unlike ``skip_initial_pending_injection_check`` (turn-1 only), a blocking
    child can never be a target of ``message_sub_agent`` — the parent is
    suspended awaiting it — so the poll is skipped on later turns too.
    """
    sub_agent = SubAgent(name="ChildAgent", llm_service=SimpleNamespace(), max_turns=3)
    context = _sub_agent_context()
    run_state = _run_state()
    run_state.is_blocking_sub_agent = True
    # Past turn 1, so the turn-1-only initial-skip path does not apply: only the
    # blocking gate can suppress the query here.
    run_state.turn_state.turn = 1

    async def _get_pending_injections(**_kwargs):
        raise AssertionError("blocking sub-agent must not query pending injections")

    async def _fake_process_chat_turn(self, context, **_kwargs):  # noqa: ANN001, ARG001
        yield (
            None,
            ChatTurnResult(
                content="Task complete.",
                tool_calls=[],
                reasoning="",
                content_start_seq=context.next_seq(),
                reasoning_start_seq=None,
            ),
        )

    async def _fake_persist_final(self, *, context, turn_result, **_kwargs):  # noqa: ANN001
        context.conversation_history.append({"role": "assistant", "content": turn_result.content})

    monkeypatch.setattr(
        "framework.agents.agent.ConversationService.get_pending_injections",
        _get_pending_injections,
    )
    monkeypatch.setattr(Agent, "_process_chat_turn", _fake_process_chat_turn)
    monkeypatch.setattr(Agent, "_persist_final_assistant_turn", _fake_persist_final)

    outcomes = await _collect_outcomes(sub_agent, context, run_state, appended_part_ids=set())

    assert outcomes == [TurnOutcome.COMPLETED]
    assert context.get_custom_metrics()["pending_injections_blocking_skip"] is True


@pytest.mark.asyncio
async def test_non_blocking_sub_agent_polls_pending_injections(monkeypatch):
    """A non-blocking (background) sub-agent still polls injections each turn."""
    sub_agent = SubAgent(name="ChildAgent", llm_service=SimpleNamespace(), max_turns=3)
    context = _sub_agent_context()
    run_state = _run_state()
    assert run_state.is_blocking_sub_agent is False
    polled = False

    async def _get_pending_injections(**_kwargs):
        nonlocal polled
        polled = True
        return []

    async def _fake_process_chat_turn(self, context, **_kwargs):  # noqa: ANN001, ARG001
        yield (
            None,
            ChatTurnResult(
                content="Task complete.",
                tool_calls=[],
                reasoning="",
                content_start_seq=context.next_seq(),
                reasoning_start_seq=None,
            ),
        )

    async def _fake_persist_final(self, *, context, turn_result, **_kwargs):  # noqa: ANN001
        context.conversation_history.append({"role": "assistant", "content": turn_result.content})

    monkeypatch.setattr(
        "framework.agents.agent.ConversationService.get_pending_injections",
        _get_pending_injections,
    )
    monkeypatch.setattr(Agent, "_process_chat_turn", _fake_process_chat_turn)
    monkeypatch.setattr(Agent, "_persist_final_assistant_turn", _fake_persist_final)

    outcomes = await _collect_outcomes(sub_agent, context, run_state, appended_part_ids=set())

    assert outcomes == [TurnOutcome.COMPLETED]
    assert polled is True
    assert "pending_injections_blocking_skip" not in context.get_custom_metrics()


@pytest.mark.asyncio
async def test_final_response_is_trace_phased(monkeypatch):
    sub_agent = SubAgent(name="ChildAgent", llm_service=SimpleNamespace(), max_turns=3)
    context = _sub_agent_context()
    context.persist_trace_phases = True
    run_state = _run_state()

    async def _get_pending_injections(**_kwargs):
        return []

    async def _fake_process_chat_turn(self, context, **_kwargs):  # noqa: ANN001, ARG001
        yield (
            None,
            ChatTurnResult(
                content="Task complete.",
                tool_calls=[],
                reasoning="looked up task state",
                content_start_seq=context.next_seq(),
                reasoning_start_seq=context.next_seq(),
            ),
        )

    async def _fake_persist_final(self, *, context, turn_result, **_kwargs):  # noqa: ANN001
        context.conversation_history.append({"role": "assistant", "content": turn_result.content})

    monkeypatch.setattr(
        "framework.agents.agent.ConversationService.get_pending_injections",
        _get_pending_injections,
    )
    monkeypatch.setattr(Agent, "_process_chat_turn", _fake_process_chat_turn)
    monkeypatch.setattr(Agent, "_persist_final_assistant_turn", _fake_persist_final)

    events, outcomes = await _collect_events_and_outcomes(sub_agent, context, run_state, appended_part_ids=set())
    phase_starts = [
        event.content["name"]
        for event in events
        if event.type == EventType.START and isinstance(event.content, dict) and event.content.get("role") == "phase"
    ]

    assert outcomes == [TurnOutcome.COMPLETED]
    assert "persist_final_response" in phase_starts


@pytest.mark.asyncio
async def test_empty_response_retry_backoff_is_trace_phased(monkeypatch):
    sub_agent = SubAgent(name="ChildAgent", llm_service=SimpleNamespace(), max_turns=3)
    context = _sub_agent_context()
    context.persist_trace_phases = True
    run_state = _run_state()
    sleep = AsyncMock()

    async def _get_pending_injections(**_kwargs):
        return []

    async def _fake_process_chat_turn(self, context, **_kwargs):  # noqa: ANN001, ARG001
        yield (
            None,
            ChatTurnResult(
                content="",
                tool_calls=[],
                reasoning="reasoned but produced no answer",
                content_start_seq=None,
                reasoning_start_seq=context.next_seq(),
            ),
        )

    monkeypatch.setattr(
        "framework.agents.agent.ConversationService.get_pending_injections",
        _get_pending_injections,
    )
    monkeypatch.setattr("framework.agents.agent.asyncio.sleep", sleep)
    monkeypatch.setattr(Agent, "_process_chat_turn", _fake_process_chat_turn)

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
async def test_parent_message_reply_is_intermediate_turn(monkeypatch):
    """A background parent-message reply must not accidentally terminate the child task."""
    sub_agent = SubAgent(name="ChildAgent", llm_service=SimpleNamespace(), max_turns=3)
    context = _sub_agent_context()
    run_state = _run_state()
    injected_part = _injected_parent_message()
    phases: list[str] = []

    async def _get_pending_injections(**_kwargs):
        return [injected_part]

    async def _fake_process_chat_turn(self, context, **_kwargs):  # noqa: ANN001, ARG001
        yield (
            None,
            ChatTurnResult(
                content="I have finished source review and am checking the account notes.",
                tool_calls=[],
                reasoning="",
                content_start_seq=context.next_seq(),
                reasoning_start_seq=None,
            ),
        )

    async def _fake_persist_final(self, *, context, turn_result, phase_text, **_kwargs):  # noqa: ANN001
        phases.append(phase_text)
        context.conversation_history.append({"role": "assistant", "content": turn_result.content})

    monkeypatch.setattr(
        "framework.agents.agent.ConversationService.get_pending_injections",
        _get_pending_injections,
    )
    monkeypatch.setattr(Agent, "_process_chat_turn", _fake_process_chat_turn)
    monkeypatch.setattr(Agent, "_persist_final_assistant_turn", _fake_persist_final)

    outcomes = await _collect_outcomes(sub_agent, context, run_state, appended_part_ids=set())

    assert outcomes == [TurnOutcome.CONTINUE]
    assert phases == ["parent_message_reply"]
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
async def test_parent_message_reply_does_not_use_or_publish_final_response_format(monkeypatch):
    sub_agent = SubAgent(name="ChildAgent", llm_service=SimpleNamespace(), max_turns=3)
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
    received_response_formats: list[dict | None] = []

    async def _get_pending_injections(**_kwargs):
        return [injected_part]

    async def _fake_process_chat_turn(self, context, *, params, **_kwargs):  # noqa: ANN001, ARG001
        received_response_formats.append(params.response_format)
        yield (
            None,
            ChatTurnResult(
                content="Still working on the delegated task.",
                tool_calls=[],
                reasoning="",
                content_start_seq=context.next_seq(),
                reasoning_start_seq=None,
            ),
        )

    async def _fake_persist_final(self, **_kwargs):  # noqa: ANN001
        return None

    monkeypatch.setattr(
        "framework.agents.agent.ConversationService.get_pending_injections",
        _get_pending_injections,
    )
    monkeypatch.setattr(Agent, "_process_chat_turn", _fake_process_chat_turn)
    monkeypatch.setattr(Agent, "_persist_final_assistant_turn", _fake_persist_final)

    events, outcomes = await _collect_events_and_outcomes(sub_agent, context, run_state, appended_part_ids=set())

    assert outcomes == [TurnOutcome.CONTINUE]
    assert received_response_formats == [None]
    assert not any(event.type == EventType.DELTA for event in events)


@pytest.mark.asyncio
async def test_pending_injection_failure_is_traced_without_crashing_the_turn(monkeypatch):
    sub_agent = SubAgent(name="ChildAgent", llm_service=SimpleNamespace(), max_turns=3)
    context = _sub_agent_context()
    run_state = _run_state()

    async def _get_pending_injections(**_kwargs):
        raise RuntimeError("database unavailable")

    async def _fake_process_chat_turn(self, context, **_kwargs):  # noqa: ANN001, ARG001
        yield (
            None,
            ChatTurnResult(
                content="Continuing the delegated task.",
                tool_calls=[],
                reasoning="",
                content_start_seq=context.next_seq(),
                reasoning_start_seq=None,
            ),
        )

    async def _fake_persist_final(self, **_kwargs):  # noqa: ANN001
        return None

    monkeypatch.setattr(
        "framework.agents.agent.ConversationService.get_pending_injections",
        _get_pending_injections,
    )
    monkeypatch.setattr(Agent, "_process_chat_turn", _fake_process_chat_turn)
    monkeypatch.setattr(Agent, "_persist_final_assistant_turn", _fake_persist_final)

    events, outcomes = await _collect_events_and_outcomes(sub_agent, context, run_state, appended_part_ids=set())

    assert outcomes == [TurnOutcome.COMPLETED]
    phase_ends = [
        event
        for event in events
        if event.type == EventType.END
        and event.metadata is not None
        and event.metadata.additional_data.get("phase_name") == "check_pending_injections"
    ]
    assert len(phase_ends) == 1
    assert phase_ends[0].content["success"] is False
    assert phase_ends[0].content["error_type"] == "RuntimeError"


@pytest.mark.asyncio
async def test_legacy_injection_without_continue_flag_completes_normally(monkeypatch):
    """Injections that omit ``continue_after_reply`` must not flip on continue behavior.

    Regression for the bug where the metadata default was True — every legacy
    or non-message injection would have permanently flagged the sub-agent as
    "expecting parent reply" and prevented normal task completion.
    """
    sub_agent = SubAgent(name="ChildAgent", llm_service=SimpleNamespace(), max_turns=3)
    context = _sub_agent_context()
    run_state = _run_state()
    legacy_part = SimpleNamespace(
        id="legacy_inject",
        seq=20,
        content="Here is some additional context for you.",
        # Note: no ``continue_after_reply`` key — represents legacy/auxiliary injections.
        extra_metadata={"source": "system"},
        started_at=datetime(2026, 8, 23, 17, 5, 5, tzinfo=timezone.utc),
    )
    phases: list[str] = []

    async def _get_pending_injections(**_kwargs):
        return [legacy_part]

    async def _fake_process_chat_turn(self, context, **_kwargs):  # noqa: ANN001, ARG001
        yield (
            None,
            ChatTurnResult(
                content="Task complete.",
                tool_calls=[],
                reasoning="",
                content_start_seq=context.next_seq(),
                reasoning_start_seq=None,
            ),
        )

    async def _fake_persist_final(self, *, context, turn_result, phase_text, **_kwargs):  # noqa: ANN001
        phases.append(phase_text)
        context.conversation_history.append({"role": "assistant", "content": turn_result.content})

    monkeypatch.setattr(
        "framework.agents.agent.ConversationService.get_pending_injections",
        _get_pending_injections,
    )
    monkeypatch.setattr(Agent, "_process_chat_turn", _fake_process_chat_turn)
    monkeypatch.setattr(Agent, "_persist_final_assistant_turn", _fake_persist_final)

    outcomes = await _collect_outcomes(sub_agent, context, run_state, appended_part_ids=set())

    # Legacy injection lacked the explicit flag, so the sub-agent must complete
    # normally rather than treat its text response as an intermediate turn.
    assert outcomes == [TurnOutcome.COMPLETED]
    assert phases == ["final"]
    assert run_state.turn_state.continue_after_parent_message_reply is False


@pytest.mark.asyncio
async def test_parent_message_continuation_survives_tool_turn_before_reply(monkeypatch):
    sub_agent = SubAgent(name="ChildAgent", llm_service=SimpleNamespace(), max_turns=3)
    context = _sub_agent_context()
    run_state = _run_state()
    injected_part = _injected_parent_message()
    appended_part_ids: set[str] = set()
    phases: list[str] = []
    turn_results = [
        ChatTurnResult(
            content="",
            tool_calls=[
                {
                    "id": "call_lookup",
                    "type": "function",
                    "function": {"name": "lookup", "arguments": "{}"},
                }
            ],
            reasoning="",
            content_start_seq=11,
            reasoning_start_seq=None,
        ),
        ChatTurnResult(
            content="I checked the lookup and found the blocker.",
            tool_calls=[],
            reasoning="",
            content_start_seq=12,
            reasoning_start_seq=None,
        ),
    ]

    async def _get_pending_injections(exclude_part_ids=None, **_kwargs):
        excluded = exclude_part_ids or set()
        return [] if injected_part.id in excluded else [injected_part]

    async def _fake_process_chat_turn(self, context, **_kwargs):  # noqa: ANN001, ARG001
        yield None, turn_results.pop(0)

    async def _fake_dispatch_tool_calls(self, **_kwargs):  # noqa: ANN001
        if False:
            yield None

    async def _fake_persist_final(self, *, context, turn_result, phase_text, **_kwargs):  # noqa: ANN001
        phases.append(phase_text)
        context.conversation_history.append({"role": "assistant", "content": turn_result.content})

    monkeypatch.setattr(
        "framework.agents.agent.ConversationService.get_pending_injections",
        _get_pending_injections,
    )
    monkeypatch.setattr(Agent, "_process_chat_turn", _fake_process_chat_turn)
    monkeypatch.setattr(Agent, "_dispatch_tool_calls", _fake_dispatch_tool_calls)
    monkeypatch.setattr(Agent, "_persist_final_assistant_turn", _fake_persist_final)

    first_outcomes = await _collect_outcomes(sub_agent, context, run_state, appended_part_ids)

    assert first_outcomes == [TurnOutcome.CONTINUE]
    assert run_state.turn_state.continue_after_parent_message_reply is True

    second_outcomes = await _collect_outcomes(sub_agent, context, run_state, appended_part_ids)

    assert second_outcomes == [TurnOutcome.CONTINUE]
    assert phases == ["parent_message_reply"]
    assert run_state.turn_state.continue_after_parent_message_reply is False
    assert strip_seq_keys(context.conversation_history[-2:]) == [
        {
            "role": "user",
            "content": _PARENT_MESSAGE_ANCHOR + "Can you give me a progress update?",
            INJECTED_CONTINUATION_KEY: True,
        },
        {"role": "assistant", "content": "I checked the lookup and found the blocker."},
    ]
    assert message_seq(context.conversation_history[-2]) == 10


@pytest.mark.asyncio
async def test_parent_message_reply_gets_continuation_turn_at_max_turn_boundary(monkeypatch):
    sub_agent = SubAgent(name="ChildAgent", llm_service=SimpleNamespace(), max_turns=1)
    context = _sub_agent_context()
    run_state = _run_state(max_turns=1)
    injected_part = _injected_parent_message()
    phases: list[str] = []
    turn_results = [
        ChatTurnResult(
            content="Quick update: I found the notes and am still working.",
            tool_calls=[],
            reasoning="",
            content_start_seq=11,
            reasoning_start_seq=None,
        ),
        ChatTurnResult(
            content="Original task complete.",
            tool_calls=[],
            reasoning="",
            content_start_seq=12,
            reasoning_start_seq=None,
        ),
    ]

    async def _get_pending_injections(exclude_part_ids=None, **_kwargs):
        excluded = exclude_part_ids or set()
        return [] if injected_part.id in excluded else [injected_part]

    async def _fake_process_chat_turn(self, context, **_kwargs):  # noqa: ANN001, ARG001
        yield None, turn_results.pop(0)

    async def _fake_persist_final(self, *, context, turn_result, phase_text, **_kwargs):  # noqa: ANN001
        phases.append(phase_text)
        context.conversation_history.append({"role": "assistant", "content": turn_result.content})

    async def _unexpected_forced_final(self, **_kwargs):  # noqa: ANN001
        raise AssertionError("parent-message continuation should not fall into forced final turn")
        yield None

    monkeypatch.setattr(
        "framework.agents.agent.ConversationService.get_pending_injections",
        _get_pending_injections,
    )
    monkeypatch.setattr(Agent, "_process_chat_turn", _fake_process_chat_turn)
    monkeypatch.setattr(Agent, "_persist_final_assistant_turn", _fake_persist_final)
    monkeypatch.setattr(Agent, "_run_forced_final_turn", _unexpected_forced_final)

    async for _event in sub_agent._run_turn_loop(context=context, run_state=run_state):
        pass

    assert phases == ["parent_message_reply", "final"]
    assert run_state.turn_budget.base_max_turns == 1
    assert run_state.turn_budget.effective_max_turns == 2
    assert run_state.turn_budget.parent_reply_extensions_granted == 1
    assert run_state.turn_state.completed is True


@pytest.mark.asyncio
async def test_completion_seam_consumes_injection_that_landed_during_final_turn(monkeypatch):
    """REGRESSION (TOCTOU drop): a parent message can land via message_sub_agent
    during the child's final turn — after that turn's top-of-turn injection check
    but while the job is still ``processing``. The completion seam re-checks for
    pending injections before the loop exits and takes one more turn to consume
    it (granting a turn extension at the max-turns boundary), so the message is
    never stranded unread."""
    sub_agent = SubAgent(name="ChildAgent", llm_service=SimpleNamespace(), max_turns=1)
    context = _sub_agent_context()
    run_state = _run_state(max_turns=1)
    late_part = SimpleNamespace(
        id="inject_late",
        seq=30,
        content="One more thing: also flag the renewal date.",
        # No ``continue_after_reply`` — a plain late instruction the child folds in.
        extra_metadata={"injected": True, "message_kind": "parent_agent_message"},
        started_at=datetime(2026, 8, 23, 17, 6, 5, tzinfo=timezone.utc),
    )
    phases: list[str] = []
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

    async def _get_pending_injections(exclude_part_ids=None, **_kwargs):
        # The message lands DURING the first (final) turn: invisible at its
        # top-of-turn check, visible from the completion recheck onward.
        if not landed:
            return []
        excluded = exclude_part_ids or set()
        return [] if late_part.id in excluded else [late_part]

    async def _fake_process_chat_turn(self, context, **_kwargs):  # noqa: ANN001, ARG001
        nonlocal landed
        result = turn_results.pop(0)
        landed = True
        yield None, result

    async def _fake_persist_final(self, *, context, turn_result, phase_text, **_kwargs):  # noqa: ANN001
        phases.append(phase_text)
        context.conversation_history.append({"role": "assistant", "content": turn_result.content})

    async def _unexpected_forced_final(self, **_kwargs):  # noqa: ANN001
        raise AssertionError("the recheck-granted turn should complete normally, not force a final turn")
        yield None

    monkeypatch.setattr(
        "framework.agents.agent.ConversationService.get_pending_injections",
        _get_pending_injections,
    )
    monkeypatch.setattr(Agent, "_process_chat_turn", _fake_process_chat_turn)
    monkeypatch.setattr(Agent, "_persist_final_assistant_turn", _fake_persist_final)
    monkeypatch.setattr(Agent, "_run_forced_final_turn", _unexpected_forced_final)

    async for _event in sub_agent._run_turn_loop(context=context, run_state=run_state):
        pass

    assert phases == ["final", "final"]
    assert run_state.turn_budget.base_max_turns == 1
    assert run_state.turn_budget.effective_max_turns == 2
    assert run_state.turn_budget.completion_continuation_rechecks == 1
    assert run_state.turn_budget.completion_continuation_extensions_granted == 1
    assert run_state.turn_state.completed is True
    # The late message was consumed exactly once on the extra turn.
    late_messages = [m for m in context.conversation_history if str(late_part.content) in str(m.get("content"))]
    assert len(late_messages) == 1


@pytest.mark.asyncio
async def test_completion_seam_does_not_loop_when_no_pending_injection(monkeypatch):
    """The completion recheck must be a no-op when nothing is pending: a normal
    completion exits immediately without burning an extra turn."""
    sub_agent = SubAgent(name="ChildAgent", llm_service=SimpleNamespace(), max_turns=3)
    context = _sub_agent_context()
    run_state = _run_state()
    poll_calls = 0

    async def _get_pending_injections(**_kwargs):
        nonlocal poll_calls
        poll_calls += 1
        return []

    async def _fake_process_chat_turn(self, context, **_kwargs):  # noqa: ANN001, ARG001
        yield (
            None,
            ChatTurnResult(
                content="Task complete.",
                tool_calls=[],
                reasoning="",
                content_start_seq=context.next_seq(),
                reasoning_start_seq=None,
            ),
        )

    async def _fake_persist_final(self, *, context, turn_result, **_kwargs):  # noqa: ANN001
        context.conversation_history.append({"role": "assistant", "content": turn_result.content})

    monkeypatch.setattr(
        "framework.agents.agent.ConversationService.get_pending_injections",
        _get_pending_injections,
    )
    monkeypatch.setattr(Agent, "_process_chat_turn", _fake_process_chat_turn)
    monkeypatch.setattr(Agent, "_persist_final_assistant_turn", _fake_persist_final)

    async def _no_children(**_kwargs):
        return False

    # A background child with no background children of its own does not wait as a manager.
    monkeypatch.setattr("framework.agents.manager_wait.has_unfinished_children", _no_children)

    async for _event in sub_agent._run_turn_loop(context=context, run_state=run_state):
        pass

    assert run_state.turn_state.completed is True
    assert run_state.turn_budget.completion_continuation_rechecks == 0
    # One turn-top check + one completion recheck, then exit (no extra turn).
    assert poll_calls == 2


@pytest.mark.asyncio
async def test_parent_message_reply_extension_cap_forces_final_turn(monkeypatch):
    sub_agent = SubAgent(name="ChildAgent", llm_service=SimpleNamespace(), max_turns=1)
    context = _sub_agent_context()
    run_state = _run_state(max_turns=1)
    injected_parts = [
        _injected_parent_message(),
        SimpleNamespace(
            id="inject_2",
            seq=20,
            content="One more quick update?",
            extra_metadata={"continue_after_reply": True},
            started_at=datetime(2026, 8, 23, 17, 7, 5, tzinfo=timezone.utc),
        ),
    ]
    phases: list[str] = []
    turn_results = [
        ChatTurnResult(
            content="Quick update: I found the notes and am still working.",
            tool_calls=[],
            reasoning="",
            content_start_seq=11,
            reasoning_start_seq=None,
        ),
        ChatTurnResult(
            content="Second update: still checking the last source.",
            tool_calls=[],
            reasoning="",
            content_start_seq=12,
            reasoning_start_seq=None,
        ),
    ]
    forced_final_calls = 0

    async def _get_pending_injections(exclude_part_ids=None, **_kwargs):
        excluded = exclude_part_ids or set()
        return [part for part in injected_parts if part.id not in excluded][:1]

    async def _fake_process_chat_turn(self, context, **_kwargs):  # noqa: ANN001, ARG001
        yield None, turn_results.pop(0)

    async def _fake_persist_final(self, *, context, turn_result, phase_text, **_kwargs):  # noqa: ANN001
        phases.append(phase_text)
        context.conversation_history.append({"role": "assistant", "content": turn_result.content})

    async def _fake_forced_final(self, *, run_state, **_kwargs):  # noqa: ANN001, ARG001
        nonlocal forced_final_calls
        forced_final_calls += 1
        run_state.turn_state.completed = True
        if False:
            yield None

    monkeypatch.setattr(
        "framework.agents.agent.ConversationService.get_pending_injections",
        _get_pending_injections,
    )
    monkeypatch.setattr(Agent, "_process_chat_turn", _fake_process_chat_turn)
    monkeypatch.setattr(Agent, "_persist_final_assistant_turn", _fake_persist_final)
    monkeypatch.setattr(Agent, "_run_forced_final_turn", _fake_forced_final)

    async for _event in sub_agent._run_turn_loop(context=context, run_state=run_state):
        pass

    assert phases == ["parent_message_reply", "parent_message_reply"]
    assert run_state.turn_budget.base_max_turns == 1
    assert run_state.turn_budget.effective_max_turns == 2
    assert run_state.turn_budget.parent_reply_extensions_granted == 1
    assert forced_final_calls == 1
    assert run_state.turn_state.completed is True


@pytest.mark.asyncio
async def test_root_model_receives_fresh_active_handles_without_persisting_stale_task_state(monkeypatch):
    """Protect observed-time narration and temporary input lifetime at the real Agent turn boundary.

    Only the scoped storage read and final persistence are mocked; this is not
    database authorization, worker-liveness or paid-model efficacy proof.
    """
    import json

    root = Agent(name="Controller", llm_service=SimpleNamespace(), enable_reflection=False)
    root._db_agent_id = "controller_agent"
    root.register_sub_agents([SubAgent(name="Readiness", llm_service=SimpleNamespace())])
    context = ExecutionContext(
        call_id="root_1", root_call_id="root_1", conversation_id="controller_conversation", conversation_history=[]
    )
    state = _run_state(max_turns=4)
    observation_times = [
        datetime(2026, 10, 24, 12, 0, second, tzinfo=timezone.utc) for second in (0, 1, 10, 11, 20, 21)
    ]
    clock = SimpleNamespace(current=observation_times[0])

    class ObservationDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.current.astimezone(tz) if tz is not None else clock.current.replace(tzinfo=None)

    query_results = iter(
        [
            (observation_times[1], [{"task_id": "readiness_task", "tool_name": "Readiness", "status": "running"}], 1),
            (observation_times[3], [], 0),
            (observation_times[5], [], 0),
        ]
    )

    async def read_catalog(runtime):
        assert runtime.identity.user_id == "owner"
        assert runtime.identity.tenant_id == "tenant"
        assert runtime.identity.agent_id == "controller_agent"
        assert runtime.conversation.conversation_id == "controller_conversation"
        assert runtime.execution.parent_call_id == runtime.execution.root_call_id == "root_1"
        completed_at, tasks, total = next(query_results)
        clock.current = completed_at
        return tasks, total

    catalog = AsyncMock(side_effect=read_catalog)
    monkeypatch.setattr("framework.agents.agent.datetime", ObservationDatetime)
    monkeypatch.setattr("framework.services.sub_agent_messaging_service.list_observed_sub_agent_tasks", catalog)
    monkeypatch.setattr("framework.agents.agent.get_tenant_id", lambda: "tenant")
    monkeypatch.setattr("framework.agents.agent.get_user_id", lambda: "owner")
    snapshots = []

    def observation_messages():
        return [
            message for message in context.conversation_history if "active_task_count" in str(message.get("content"))
        ]

    async def model(self, context, **kwargs):
        messages = observation_messages()
        assert len(messages) == 1
        content = messages[0]["content"]
        snapshots.append(json.loads(content.split("\n")[1]))
        assert "Tasks can change while you generate a response" in content
        assert "including tool, provider or child waits" in content
        clock.current = clock.current.replace(second=clock.current.second + 7)
        if len(snapshots) == 3:
            raise ValueError("scripted model failure")
        yield (
            None,
            ChatTurnResult(
                content="Interim update", tool_calls=[], reasoning="", content_start_seq=1, reasoning_start_seq=None
            ),
        )

    async def persist(self, **kwargs):
        assert not observation_messages(), "temporary observations must be removed before final persistence"

    monkeypatch.setattr(Agent, "_process_chat_turn", model)
    monkeypatch.setattr(Agent, "_persist_final_assistant_turn", persist)
    for started_at in observation_times[:4:2]:
        clock.current = started_at
        await _collect_outcomes(root, context, state, set())
        assert not observation_messages()
    clock.current = observation_times[4]
    with pytest.raises(ValueError, match="scripted model failure"):
        await _collect_outcomes(root, context, state, set())
    assert not observation_messages()
    assert snapshots == [
        {
            "observation_started_at": observation_times[0].isoformat(),
            "observation_completed_at": observation_times[1].isoformat(),
            "active_task_count": 1,
            "tasks": [{"task_id": "readiness_task", "tool_name": "Readiness", "status": "running"}],
            "truncated": False,
        },
        {
            "observation_started_at": observation_times[2].isoformat(),
            "observation_completed_at": observation_times[3].isoformat(),
            "active_task_count": 0,
            "tasks": [],
            "truncated": False,
        },
        {
            "observation_started_at": observation_times[4].isoformat(),
            "observation_completed_at": observation_times[5].isoformat(),
            "active_task_count": 0,
            "tasks": [],
            "truncated": False,
        },
    ]
    assert catalog.await_count == 3  # One bounded storage read per actual model turn, never per task.
