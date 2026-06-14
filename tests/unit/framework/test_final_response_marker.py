"""Tests for the ``final_response: True`` marker on agent_text rows.

The marker lands ONLY when ``_persist_final_assistant_turn`` is called
with ``phase_text == "final"``. Pre-tool rows still have an associated
tool call. ``parent_message_reply`` rows are intermediate side-channel
responses, not the run's final answer. ``final_no_tools`` is the
max_turns escape hatch (an incomplete answer, not a deliberate run end).

The marker merges into ``extra_metadata`` rather than overwriting, so
existing keys (reflection_history, stream_state, etc.) survive.
"""

from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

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
from framework.models.executable import ExecutionContext
from framework.utils.kwargs_utils import build_call_id

pytestmark = pytest.mark.unit


def _turn_result(content: str = "final answer") -> ChatTurnResult:
    return ChatTurnResult(
        content=content,
        tool_calls=[],
        reasoning="",
        content_start_seq=10,
        reasoning_start_seq=None,
        content_started_at=datetime(2026, 5, 9),
        content_completed_at=datetime(2026, 5, 9),
    )


def _run_state() -> _RunState:
    return _RunState(
        request_context=RuntimeContext(),
        response_chain=MagicMock(),
        executor=MagicMock(),
        params=LLMCallOverrides(model="openai/gpt-5.4"),
        system_messages=[],
        tools=[],
        injection_invariants=RuntimeContextInvariants(),
        max_turns=10,
        max_reflection_attempts=1,
        effective_capabilities={"planning": False, "reflection": False},
        normalized_user_input="hello",
        original_user_content="hello",
        reflection_history=[],
        turn_state=TurnState(),
        llmobs_handle=None,
        execution_start=0.0,
    )


def _context(parent_call_id: str | None = None) -> ExecutionContext:
    return ExecutionContext(
        call_id=build_call_id("agent"),
        parent_call_id=parent_call_id,
        root_call_id=parent_call_id or "root",
        conversation_id="conv_marker_test",
        message_id="m1",
        conversation_history=[],
    )


@pytest.mark.asyncio
async def test_final_phase_sets_final_response_marker_in_extra_metadata():
    agent = Agent(name="MarkerAgent")
    captured_metadata: dict = {}

    async def _fake_complete(**kwargs):
        captured_metadata.update(kwargs.get("extra_metadata") or {})

    agent._record_agent_reasoning_segment_safe = AsyncMock()
    agent._complete_or_record_turn_text = _fake_complete

    context = _context()
    run_state = _run_state()
    await agent._persist_final_assistant_turn(
        context=context,
        run_state=run_state,
        turn_result=_turn_result(),
        will_reflect=False,
        phase_text="final",
        phase_reasoning="final_reasoning",
    )

    assert captured_metadata.get("final_response") is True


@pytest.mark.asyncio
async def test_parent_message_reply_phase_does_not_set_final_response_marker():
    agent = Agent(name="MarkerAgent")
    captured_metadata: dict = {}

    async def _fake_complete(**kwargs):
        captured_metadata.update(kwargs.get("extra_metadata") or {})

    agent._record_agent_reasoning_segment_safe = AsyncMock()
    agent._complete_or_record_turn_text = _fake_complete

    context = _context(parent_call_id="parent_call_xyz")
    run_state = _run_state()
    await agent._persist_final_assistant_turn(
        context=context,
        run_state=run_state,
        turn_result=_turn_result(content="parent reply"),
        will_reflect=False,
        phase_text="parent_message_reply",
        phase_reasoning="parent_message_reply_reasoning",
    )

    assert "final_response" not in captured_metadata


@pytest.mark.asyncio
async def test_final_no_tools_phase_does_not_set_final_response_marker():
    """``final_no_tools`` is the max_turns escape hatch — not a deliberate run termination."""
    agent = Agent(name="MarkerAgent")
    captured_metadata: dict = {}

    async def _fake_complete(**kwargs):
        captured_metadata.update(kwargs.get("extra_metadata") or {})

    agent._record_agent_reasoning_segment_safe = AsyncMock()
    agent._complete_or_record_turn_text = _fake_complete

    context = _context()
    run_state = _run_state()
    await agent._persist_final_assistant_turn(
        context=context,
        run_state=run_state,
        turn_result=_turn_result(content="forced final"),
        will_reflect=False,
        phase_text="final_no_tools",
        phase_reasoning="final_no_tools_reasoning",
    )

    assert "final_response" not in captured_metadata


@pytest.mark.asyncio
async def test_final_phase_merges_marker_with_existing_reflection_metadata():
    """Reflection metadata + final_response coexist in extra_metadata."""
    agent = Agent(name="MarkerAgent")
    captured_metadata: dict = {}

    async def _fake_complete(**kwargs):
        captured_metadata.update(kwargs.get("extra_metadata") or {})

    agent._record_agent_reasoning_segment_safe = AsyncMock()
    agent._complete_or_record_turn_text = _fake_complete

    context = _context()
    run_state = _run_state()
    # Simulate a reflection that ran and was approved.
    run_state.reflection_history = [{"adequate": True, "attempt": 1, "max_attempts": 1, "critique": ""}]

    await agent._persist_final_assistant_turn(
        context=context,
        run_state=run_state,
        turn_result=_turn_result(),
        will_reflect=False,
        phase_text="final",
        phase_reasoning="final_reasoning",
    )

    assert captured_metadata.get("final_response") is True
    # Reflection-summary metadata also lands.
    assert "reflection_history" in captured_metadata or "reflection_attempts" in captured_metadata


def test_persist_final_source_only_marks_final_phase():
    """Source-level invariant: the marker is set inside the phase=='final' branch only."""
    import inspect

    source = inspect.getsource(Agent._persist_final_assistant_turn)
    # The marker assignment must be guarded by phase_text == "final".
    assert 'phase_text == "final"' in source
    # The marker assignment appears once and is conditional.
    assert source.count('"final_response"') == 1


@pytest.mark.asyncio
async def test_pretool_phase_no_marker():
    """``_dispatch_tool_calls`` writes pre-tool agent_text via
    ``_complete_or_record_turn_text(phase='pre-tool')``. Source inspection
    confirms the marker is never added in that branch.
    """
    import inspect

    dispatch_source = inspect.getsource(Agent._dispatch_tool_calls)
    # The pre-tool persist call uses phase="pre-tool" and passes neither
    # extra_metadata nor any final_response key.
    assert 'phase="pre-tool"' in dispatch_source
    # Specifically, no final_response marker is added in dispatch_tool_calls.
    assert "final_response" not in dispatch_source
