"""Mid-turn delivery of user artifact-action events to the ROOT agent.

The root history is rebuilt once per run at setup, so a user's sidebar plan/table
edit made while the agent is working is otherwise invisible until the next user
message — and the agent can semantically revert it ("the plan state drifted again
… so I'm closing it"). ``_run_turn`` polls ``artifact_action`` system events that
landed past the root user-message sequence and appends them as user-role continuations,
exactly as sub-agent parent injections are appended.

These tests stub the LLM turn loop (mirroring ``test_sub_agent_parent_messages``)
and the ``ConversationService`` query; the SQL filter itself is pinned in
``test_root_artifact_action_parts_after_seq_filters_to_user_action_events``.
"""

from datetime import datetime, timezone
from types import SimpleNamespace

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
from framework.agents.message_seq import SEQ_KEY, message_seq
from framework.agents.sub_agent import SubAgent
from framework.execution.runtime_context import RuntimeContext
from framework.models.executable import EventType, ExecutionContext
from tests.utils.postgresql_helpers import compile_postgresql_sql, make_postgresql_db

pytestmark = pytest.mark.unit

_EDIT_CONTENT = (
    "<system_events><artifact_action id='art_1' type='draft_plan' action='user_edited'>"
    "User reopened step_2</artifact_action></system_events>"
)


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


def _run_state(*, max_turns: int = 3, root_user_message_seq: int | None = 5) -> _RunState:
    run_state = _RunState(
        request_context=RuntimeContext(),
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
    run_state.root_user_message_seq = root_user_message_seq
    return run_state


_EDIT_STARTED_AT = datetime(2026, 8, 23, 17, 4, 5, tzinfo=timezone.utc)
# The delivered continuation is a replayed user-role row, so it carries the
# same ``<sent_at/>`` anchor every other replayed user row does.
_EDIT_ANCHOR = '<turn_context>\n<sent_at utc="2026-08-23T17:04:05+00:00"/>\n</turn_context>\n\n'


def _edit_part(*, part_id: str = "ctx_action_art_1_user_edited_e1", seq: int = 10) -> SimpleNamespace:
    return SimpleNamespace(
        id=part_id,
        seq=seq,
        content=_EDIT_CONTENT,
        extra_metadata={"trigger_type": "artifact_action"},
        started_at=_EDIT_STARTED_AT,
    )


def _completing_chat_turn():
    async def _fake_process_chat_turn(self, context, **_kwargs):  # noqa: ANN001, ARG001
        yield (
            None,
            ChatTurnResult(
                content="Acknowledged your edit.",
                tool_calls=[],
                reasoning="",
                content_start_seq=context.next_seq(),
                reasoning_start_seq=None,
            ),
        )

    return _fake_process_chat_turn


async def _fake_persist_final(self, *, context, turn_result, **_kwargs):  # noqa: ANN001
    context.conversation_history.append({"role": "assistant", "content": turn_result.content})


async def _collect_outcomes(agent, context, run_state, *, appended_part_ids: set[str]):
    outcomes = []
    async for _event, outcome in agent._run_turn(
        context=context,
        run_state=run_state,
        conversation_part_ids_appended_as_continuations=appended_part_ids,
    ):
        if outcome is not None:
            outcomes.append(outcome)
    return outcomes


async def _collect_events_and_outcomes(agent, context, run_state, *, appended_part_ids: set[str]):
    events = []
    outcomes = []
    async for event, outcome in agent._run_turn(
        context=context,
        run_state=run_state,
        conversation_part_ids_appended_as_continuations=appended_part_ids,
    ):
        if event is not None:
            events.append(event)
        if outcome is not None:
            outcomes.append(outcome)
    return events, outcomes


def _phase_events(events, event_type: EventType, phase_name: str):
    return [
        event
        for event in events
        if event.type == event_type
        and event.metadata is not None
        and event.metadata.additional_data.get("phase_name") == phase_name
    ]


@pytest.mark.asyncio
async def test_mid_turn_artifact_edit_reaches_root_agent_exactly_once(monkeypatch):
    agent = Agent(name="MainAgent", llm_service=SimpleNamespace(), max_turns=3)
    context = _root_context()
    run_state = _run_state()
    edit_part = _edit_part()
    query_calls: list[int] = []

    async def _get_root_artifact_action_parts_after_seq(*, conversation_id, after_seq, exclude_part_ids=None):
        query_calls.append(after_seq)
        return [edit_part]

    monkeypatch.setattr(
        "framework.agents.agent.ConversationService.get_root_artifact_action_parts_after_seq",
        _get_root_artifact_action_parts_after_seq,
    )
    monkeypatch.setattr(Agent, "_process_chat_turn", _completing_chat_turn())
    monkeypatch.setattr(Agent, "_persist_final_assistant_turn", _fake_persist_final)

    appended_part_ids: set[str] = set()
    outcomes = await _collect_outcomes(agent, context, run_state, appended_part_ids=appended_part_ids)

    assert outcomes == [TurnOutcome.COMPLETED]
    # Queried against the root user-message seq, not re-loaded history.
    assert query_calls == [5]
    edit_messages = [m for m in context.conversation_history if _EDIT_CONTENT in str(m.get("content"))]
    assert len(edit_messages) == 1
    # Delivered as a marked user continuation carrying its source row seq.
    anchored_edit = dict(edit_messages[0])
    anchored_edit.pop(SEQ_KEY, None)
    assert anchored_edit == {
        "role": "user",
        "content": _EDIT_ANCHOR + _EDIT_CONTENT,
        INJECTED_CONTINUATION_KEY: True,
    }
    assert message_seq(edit_messages[0]) == 10
    assert edit_part.id in appended_part_ids


@pytest.mark.asyncio
async def test_artifact_edit_not_redelivered_on_subsequent_iterations(monkeypatch):
    agent = Agent(name="MainAgent", llm_service=SimpleNamespace(), max_turns=3)
    context = _root_context()
    run_state = _run_state()
    edit_part = _edit_part()

    async def _get_root_artifact_action_parts_after_seq(*, conversation_id, after_seq, exclude_part_ids=None):
        excluded = exclude_part_ids or set()
        return [] if edit_part.id in excluded else [edit_part]

    monkeypatch.setattr(
        "framework.agents.agent.ConversationService.get_root_artifact_action_parts_after_seq",
        _get_root_artifact_action_parts_after_seq,
    )
    monkeypatch.setattr(Agent, "_process_chat_turn", _completing_chat_turn())
    monkeypatch.setattr(Agent, "_persist_final_assistant_turn", _fake_persist_final)

    appended_part_ids: set[str] = set()
    await _collect_outcomes(agent, context, run_state, appended_part_ids=appended_part_ids)
    await _collect_outcomes(agent, context, run_state, appended_part_ids=appended_part_ids)

    edit_messages = [m for m in context.conversation_history if _EDIT_CONTENT in str(m.get("content"))]
    assert len(edit_messages) == 1


@pytest.mark.asyncio
async def test_root_delivery_skipped_without_root_user_message_seq(monkeypatch):
    """A run with no root user-message seq has no delivery rail
    and must never issue the query."""
    agent = Agent(name="MainAgent", llm_service=SimpleNamespace(), max_turns=3)
    context = _root_context()
    run_state = _run_state(root_user_message_seq=None)

    async def _get_root_artifact_action_parts_after_seq(**_kwargs):
        raise AssertionError("no root user-message seq: the artifact-action query must be skipped")

    monkeypatch.setattr(
        "framework.agents.agent.ConversationService.get_root_artifact_action_parts_after_seq",
        _get_root_artifact_action_parts_after_seq,
    )
    monkeypatch.setattr(Agent, "_process_chat_turn", _completing_chat_turn())
    monkeypatch.setattr(Agent, "_persist_final_assistant_turn", _fake_persist_final)

    outcomes = await _collect_outcomes(agent, context, run_state, appended_part_ids=set())

    assert outcomes == [TurnOutcome.COMPLETED]


@pytest.mark.asyncio
async def test_turn_and_completion_continuation_queries_are_traced(monkeypatch):
    """The two root continuation reads are visible as their own awaited work."""
    agent = Agent(name="MainAgent", llm_service=SimpleNamespace(), max_turns=3)
    context = _root_context()
    run_state = _run_state()
    query_calls: list[int] = []

    async def _get_root_artifact_action_parts_after_seq(*, after_seq, **_kwargs):
        query_calls.append(after_seq)
        return []

    monkeypatch.setattr(
        "framework.agents.agent.ConversationService.get_root_artifact_action_parts_after_seq",
        _get_root_artifact_action_parts_after_seq,
    )
    monkeypatch.setattr(Agent, "_process_chat_turn", _completing_chat_turn())
    monkeypatch.setattr(Agent, "_persist_final_assistant_turn", _fake_persist_final)

    events = [event async for event in agent._run_turn_loop(context=context, run_state=run_state)]
    assert query_calls == [5, 5]
    for phase_name in ("check_turn_continuations", "check_completion_continuations"):
        assert len(_phase_events(events, EventType.START, phase_name)) == 1
        assert len(_phase_events(events, EventType.END, phase_name)) == 1
    completion_end = _phase_events(events, EventType.END, "check_completion_continuations")[0]
    assert completion_end.content["result"] == {"turn": 1, "pending": False}


@pytest.mark.asyncio
async def test_sub_agent_scope_never_polls_root_artifact_actions(monkeypatch):
    """Sub-agent scope is unchanged: the root artifact-action rail is root-only, so a
    sub-agent turn must never issue the query."""
    sub_agent = SubAgent(name="ChildAgent", llm_service=SimpleNamespace(), max_turns=3)
    context = _sub_agent_context()
    run_state = _run_state()

    async def _get_root_artifact_action_parts_after_seq(**_kwargs):
        raise AssertionError("sub-agent scope must not poll root artifact-action events")

    async def _get_pending_injections(**_kwargs):
        return []

    monkeypatch.setattr(
        "framework.agents.agent.ConversationService.get_root_artifact_action_parts_after_seq",
        _get_root_artifact_action_parts_after_seq,
    )
    monkeypatch.setattr(
        "framework.agents.agent.ConversationService.get_pending_injections",
        _get_pending_injections,
    )
    monkeypatch.setattr(Agent, "_process_chat_turn", _completing_chat_turn())
    monkeypatch.setattr(Agent, "_persist_final_assistant_turn", _fake_persist_final)

    outcomes = await _collect_outcomes(sub_agent, context, run_state, appended_part_ids=set())

    assert outcomes == [TurnOutcome.COMPLETED]


@pytest.mark.asyncio
async def test_artifact_action_query_failure_does_not_crash_turn(monkeypatch):
    agent = Agent(name="MainAgent", llm_service=SimpleNamespace(), max_turns=3)
    context = _root_context()
    run_state = _run_state()

    async def _get_root_artifact_action_parts_after_seq(**_kwargs):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(
        "framework.agents.agent.ConversationService.get_root_artifact_action_parts_after_seq",
        _get_root_artifact_action_parts_after_seq,
    )
    monkeypatch.setattr(Agent, "_process_chat_turn", _completing_chat_turn())
    monkeypatch.setattr(Agent, "_persist_final_assistant_turn", _fake_persist_final)

    events = [
        event
        async for event in agent._run_turn_loop(
            context=context,
            run_state=run_state,
        )
    ]

    # Best-effort: the failed query is swallowed and the turn still completes.
    assert run_state.turn_state.completed is True
    assert not [m for m in context.conversation_history if _EDIT_CONTENT in str(m.get("content"))]
    for phase_name in ("check_turn_continuations", "check_completion_continuations"):
        phase_ends = _phase_events(events, EventType.END, phase_name)
        assert len(phase_ends) == 1
        assert phase_ends[0].content["success"] is False
        assert phase_ends[0].content["error_type"] == "RuntimeError"


@pytest.mark.asyncio
async def test_completion_seam_delivers_artifact_action_that_landed_during_final_turn(monkeypatch):
    """An artifact action that lands during the root agent's final turn — after its top-of-turn
    poll — must not be stranded: the completion seam rechecks and takes one more turn
    to deliver it."""
    agent = Agent(name="MainAgent", llm_service=SimpleNamespace(), max_turns=1)
    context = _root_context()
    run_state = _run_state(max_turns=1)
    edit_part = _edit_part()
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
            content="Acknowledged — folding in your edit.",
            tool_calls=[],
            reasoning="",
            content_start_seq=12,
            reasoning_start_seq=None,
        ),
    ]

    async def _get_root_artifact_action_parts_after_seq(*, conversation_id, after_seq, exclude_part_ids=None):
        # Lands DURING the first (final) turn: invisible at its top-of-turn poll,
        # visible from the completion recheck onward.
        if not landed:
            return []
        excluded = exclude_part_ids or set()
        return [] if edit_part.id in excluded else [edit_part]

    async def _fake_process_chat_turn(self, context, **_kwargs):  # noqa: ANN001, ARG001
        nonlocal landed
        result = turn_results.pop(0)
        landed = True
        yield None, result

    async def _unexpected_forced_final(self, **_kwargs):  # noqa: ANN001
        raise AssertionError("the recheck-granted turn should complete normally, not force a final turn")
        yield None

    monkeypatch.setattr(
        "framework.agents.agent.ConversationService.get_root_artifact_action_parts_after_seq",
        _get_root_artifact_action_parts_after_seq,
    )
    monkeypatch.setattr(Agent, "_process_chat_turn", _fake_process_chat_turn)
    monkeypatch.setattr(Agent, "_persist_final_assistant_turn", _fake_persist_final)
    monkeypatch.setattr(Agent, "_run_forced_final_turn", _unexpected_forced_final)

    events = [event async for event in agent._run_turn_loop(context=context, run_state=run_state)]

    assert run_state.turn_budget.completion_continuation_rechecks == 1
    assert run_state.turn_budget.completion_continuation_extensions_granted == 1
    assert run_state.turn_state.completed is True
    edit_messages = [m for m in context.conversation_history if _EDIT_CONTENT in str(m.get("content"))]
    assert len(edit_messages) == 1
    completion_end = _phase_events(events, EventType.END, "check_completion_continuations")[0]
    assert completion_end.content["result"]["pending"] is True


class _CapturingSelectSession:
    """Session stub that records the SELECT statement and returns no rows."""

    def __init__(self) -> None:
        self.statements: list[object] = []

    async def __aenter__(self) -> "_CapturingSelectSession":
        return self

    async def __aexit__(self, *_args: object) -> bool:
        return False

    async def execute(self, statement: object, params: object = None) -> object:
        self.statements.append(statement)

        class _Result:
            def scalars(_self) -> object:
                class _Scalars:
                    def all(__self) -> list[object]:
                        return []

                return _Scalars()

        return _Result()


@pytest.mark.asyncio
async def test_root_artifact_action_parts_after_seq_filters_to_user_action_events():
    """Pins the SQL filter: only top-level ``artifact_action`` system events past
    the root user-message sequence. ``artifact_summary``/``ctx_summary`` upserts (a different
    ``trigger_type`` at their original seq) are excluded by construction."""
    db = make_postgresql_db()
    session = _CapturingSelectSession()
    db._async_session_factory = lambda: session

    result = await db.get_root_artifact_action_parts_after_seq("conv_1", after_seq=42)

    assert result == []
    assert len(session.statements) == 1
    sql = compile_postgresql_sql(session.statements[0])
    assert "conversation_parts.part_type = 'system_event'" in sql
    assert "conversation_parts.parent_call_id IS NULL" in sql
    assert "conversation_parts.seq > 42" in sql
    assert "extra_metadata->>'trigger_type' = 'artifact_action'" in sql
    # The filter never widens to summary upserts.
    assert "artifact_summary" not in sql


@pytest.mark.asyncio
async def test_root_artifact_action_parts_after_seq_excludes_already_appended_ids(monkeypatch):
    """The Python-side ``exclude_part_ids`` guard drops already-appended rows."""
    db = make_postgresql_db()
    delivered = _edit_part(part_id="ctx_action_art_1_user_edited_e1", seq=10)
    fresh = _edit_part(part_id="ctx_action_art_1_user_edited_e2", seq=11)

    class _RowSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def execute(self, statement, params=None):
            class _Result:
                def scalars(_self):
                    class _Scalars:
                        def all(__self):
                            return [delivered, fresh]

                    return _Scalars()

            return _Result()

    db._async_session_factory = lambda: _RowSession()
    monkeypatch.setattr(db, "_conversation_part_to_data", lambda part: part)

    result = await db.get_root_artifact_action_parts_after_seq("conv_1", after_seq=5, exclude_part_ids={delivered.id})

    assert [p.id for p in result] == [fresh.id]
