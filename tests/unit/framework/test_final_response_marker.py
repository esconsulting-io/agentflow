"""Tests for the ``final_response: True`` marker on agent_text rows.

The marker lands when ``_persist_final_assistant_turn`` is called with
``is_final=True``. That covers both the deliberate ``final`` phase and the
``final_no_tools`` max_turns wrap-up — downstream consumers key on the flag
to find the run's terminal answer, and a max_turns answer is still the answer
the user receives. ``parent_message_reply`` rows are intermediate
side-channel responses, so they pass ``is_final=False`` and stay unmarked.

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
from framework.services.execution_service import ExecutionService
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


def _run_state(
    *,
    origin_type: str | None = None,
    response_format: dict | None = None,
) -> _RunState:
    return _RunState(
        request_context=RuntimeContext(memory_enabled=True, origin_type=origin_type),
        response_chain=MagicMock(),
        executor=MagicMock(),
        params=LLMCallOverrides(
            model="openai/gpt-5.4",
            response_format=response_format,
        ),
        system_messages=[],
        tools=[],
        injection_invariants=RuntimeContextInvariants(),
        max_turns=10,
        max_reflection_attempts=1,
        effective_reflection=False,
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


def _capture_agent() -> tuple[Agent, dict]:
    agent = Agent(name="MarkerAgent")
    captured_metadata: dict = {}

    async def _fake_complete(**kwargs):
        captured_metadata.update(kwargs.get("extra_metadata") or {})

    agent._record_agent_reasoning_segment_safe = AsyncMock()
    agent._complete_or_record_turn_text = _fake_complete
    return agent, captured_metadata


@pytest.mark.asyncio
async def test_final_phase_sets_final_response_marker_in_extra_metadata():
    agent, captured_metadata = _capture_agent()

    await agent._persist_final_assistant_turn(
        context=_context(),
        run_state=_run_state(),
        turn_result=_turn_result(),
        will_reflect=False,
        phase_text="final",
        phase_reasoning="final_reasoning",
        is_final=True,
    )

    assert captured_metadata.get("final_response") is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response_format", "expected_kind"),
    [
        (None, "text"),
        ({"type": "json_object"}, "json"),
        (
            {
                "type": "json_schema",
                "json_schema": {
                    "name": "classification",
                    "strict": True,
                    "schema": {
                        "type": "object",
                        "properties": {"type": {"type": "string"}},
                        "required": ["type"],
                        "additionalProperties": False,
                    },
                },
            },
            "json",
        ),
    ],
)
async def test_final_workflow_response_persists_output_contract(response_format, expected_kind):
    agent, captured_metadata = _capture_agent()

    await agent._persist_final_assistant_turn(
        context=_context(),
        run_state=_run_state(origin_type="workflow_chat", response_format=response_format),
        turn_result=_turn_result(),
        will_reflect=False,
        phase_text="final",
        phase_reasoning="final_reasoning",
        is_final=True,
    )

    assert captured_metadata["workflow_output"] == {
        "version": 1,
        "kind": expected_kind,
    }


@pytest.mark.asyncio
async def test_final_user_chat_response_does_not_persist_workflow_output_contract():
    agent, captured_metadata = _capture_agent()

    await agent._persist_final_assistant_turn(
        context=_context(),
        run_state=_run_state(origin_type="user_chat", response_format={"type": "json_object"}),
        turn_result=_turn_result(),
        will_reflect=False,
        phase_text="final",
        phase_reasoning="final_reasoning",
        is_final=True,
    )

    assert "workflow_output" not in captured_metadata


@pytest.mark.asyncio
async def test_parent_message_reply_phase_does_not_set_final_response_marker():
    agent, captured_metadata = _capture_agent()

    await agent._persist_final_assistant_turn(
        context=_context(parent_call_id="parent_call_xyz"),
        run_state=_run_state(),
        turn_result=_turn_result(content="parent reply"),
        will_reflect=False,
        phase_text="parent_message_reply",
        phase_reasoning="parent_message_reply_reasoning",
        is_final=False,
    )

    assert "final_response" not in captured_metadata


@pytest.mark.asyncio
async def test_final_no_tools_phase_sets_final_response_marker():
    """``final_no_tools`` is the max_turns wrap-up — still the run's final answer."""
    agent, captured_metadata = _capture_agent()

    await agent._persist_final_assistant_turn(
        context=_context(),
        run_state=_run_state(),
        turn_result=_turn_result(content="forced final"),
        will_reflect=False,
        phase_text="final_no_tools",
        phase_reasoning="final_no_tools_reasoning",
        is_final=True,
    )

    assert captured_metadata.get("final_response") is True


@pytest.mark.asyncio
async def test_final_phase_merges_marker_with_existing_reflection_metadata():
    """Reflection metadata + final_response coexist in extra_metadata."""
    agent, captured_metadata = _capture_agent()

    run_state = _run_state()
    # Simulate a reflection that ran and was approved.
    run_state.reflection_history = [{"outcome": "passed", "attempt": 1, "max_attempts": 1, "critique": ""}]

    await agent._persist_final_assistant_turn(
        context=_context(),
        run_state=run_state,
        turn_result=_turn_result(),
        will_reflect=False,
        phase_text="final",
        phase_reasoning="final_reasoning",
        is_final=True,
    )

    assert captured_metadata.get("final_response") is True
    # Reflection-summary metadata also lands.
    assert "reflection_history" in captured_metadata or "reflection_attempts" in captured_metadata


@pytest.mark.asyncio
async def test_empty_turn_text_skips_agent_text_persistence(monkeypatch):
    agent = Agent(name="MarkerAgent")
    checkpoint = AsyncMock()
    record = AsyncMock()
    enqueue = AsyncMock()
    monkeypatch.setattr(ExecutionService, "checkpoint_assistant_message_state", checkpoint)
    monkeypatch.setattr(ExecutionService, "record_agent_text_segment", record)
    monkeypatch.setattr("framework.agents.agent.enqueue_outbox", enqueue)

    turn_result = _turn_result(content="")
    turn_result.durable_text_part_id = "stream_text_10"

    await agent._complete_or_record_turn_text(
        context=_context(),
        parent_call_id=None,
        turn_result=turn_result,
        phase="final",
        use_outbox=True,
        outbox_part_id="outbox_text_10",
        extra_metadata={"final_response": True},
    )

    checkpoint.assert_not_called()
    record.assert_not_called()
    enqueue.assert_not_called()
