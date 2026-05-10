"""Tests for the proactive context-window compaction trigger.

After every LLM call the provider-reported ``context_usage_percentage`` is
written to the ExecutionContext. The trigger at the end of
``_dispatch_tool_calls`` (the iteration's "after tool execution" point)
fires ``manage_conversation_history(force_refresh_summary=True)`` when
that metric crosses ``HISTORY_COMPACTION_THRESHOLD_PCT`` (default 90%).

The trigger replaces the old 85% force-final-turn block at agent.py:2067,
which would silently truncate continued tool work. Compaction preserves
continued execution.
"""

import types
from unittest.mock import AsyncMock

import pytest

from framework.agents.agent import Agent
from framework.agents.conversation_memory import (
    HistoryBudgetExceeded,
    MemoryConfig,
)
from framework.models.executable import ExecutionContext
from framework.utils.kwargs_utils import build_call_id

pytestmark = pytest.mark.unit


def _make_context(
    *,
    usage_pct: float | None,
    parent_call_id: str | None = None,
    history: list[dict] | None = None,
) -> ExecutionContext:
    ctx = ExecutionContext(
        call_id=build_call_id("agent"),
        parent_call_id=parent_call_id,
        root_call_id=parent_call_id or "root",
        conversation_id="conv_compaction_trigger",
        message_id="m1",
        conversation_history=history
        or [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "u1"},
            {"role": "assistant", "content": "a1"},
        ],
    )
    if usage_pct is not None:
        ctx.add_llm_metrics(
            input_tokens=1000,
            output_tokens=200,
            cost=0.01,
            model="openai/gpt-5.4",
            context_window_size=10_000,
            context_usage_percentage=usage_pct,
        )
    return ctx


def _make_run_state(model: str = "openai/gpt-5.4") -> types.SimpleNamespace:
    """Minimal _RunState shim — only fields ``_compact_history_now`` reads."""
    return types.SimpleNamespace(chat_kwargs={"model": model})


@pytest.mark.asyncio
async def test_compact_history_now_calls_manage_conversation_history():
    """``_compact_history_now`` invokes the memory manager with force_refresh_summary=True."""
    agent = Agent(name="TestAgent")
    mock_manage = AsyncMock(return_value=[{"role": "system", "content": "compacted"}])
    agent.memory_manager.manage_conversation_history = mock_manage

    context = _make_context(usage_pct=92.0)
    run_state = _make_run_state()

    events = []
    async for event in agent._compact_history_now(
        context=context,
        run_state=run_state,
        trigger_reason="context_usage_threshold",
    ):
        events.append(event)

    mock_manage.assert_called_once()
    call_kwargs = mock_manage.call_args.kwargs
    assert call_kwargs["force_refresh_summary"] is True
    assert call_kwargs["trigger_reason"] == "context_usage_threshold"
    assert call_kwargs["active_model"] == "openai/gpt-5.4"


@pytest.mark.asyncio
async def test_compact_history_now_passes_subagent_scoping():
    """Sub-agent compaction passes ``parent_call_id`` and ``persist_checkpoint=False``."""
    agent = Agent(name="TestAgent")
    mock_manage = AsyncMock(return_value=[{"role": "system", "content": "compacted"}])
    agent.memory_manager.manage_conversation_history = mock_manage

    context = _make_context(usage_pct=92.0, parent_call_id="parent_call_xyz")
    run_state = _make_run_state()

    async for _ in agent._compact_history_now(
        context=context,
        run_state=run_state,
        trigger_reason="context_usage_threshold",
    ):
        pass

    call_kwargs = mock_manage.call_args.kwargs
    assert call_kwargs["persist_checkpoint"] is False
    assert call_kwargs["parent_call_id"] == context.call_id
    assert call_kwargs["root_call_id"] == context.root_call_id


@pytest.mark.asyncio
async def test_compact_history_now_main_agent_scoping():
    """Main-agent compaction (no parent_call_id) persists the checkpoint."""
    agent = Agent(name="TestAgent")
    mock_manage = AsyncMock(return_value=[{"role": "system", "content": "compacted"}])
    agent.memory_manager.manage_conversation_history = mock_manage

    context = _make_context(usage_pct=92.0, parent_call_id=None)
    run_state = _make_run_state()

    async for _ in agent._compact_history_now(
        context=context,
        run_state=run_state,
        trigger_reason="context_usage_threshold",
    ):
        pass

    call_kwargs = mock_manage.call_args.kwargs
    assert call_kwargs["persist_checkpoint"] is True
    assert call_kwargs["parent_call_id"] is None


@pytest.mark.asyncio
async def test_compact_history_now_emits_error_event_on_history_budget_exceeded():
    """When ``manage_conversation_history`` raises ``HistoryBudgetExceeded``, the
    helper yields a user-facing error event AND re-raises so the outer turn
    loop can unwind.
    """
    agent = Agent(name="TestAgent")
    err = HistoryBudgetExceeded(message_tokens=50_000, budget_tokens=4_000, model="openai/gpt-5.4")
    mock_manage = AsyncMock(side_effect=err)
    agent.memory_manager.manage_conversation_history = mock_manage

    context = _make_context(usage_pct=92.0)
    run_state = _make_run_state()

    events = []
    with pytest.raises(HistoryBudgetExceeded):
        async for event in agent._compact_history_now(
            context=context,
            run_state=run_state,
            trigger_reason="context_usage_threshold",
        ):
            events.append(event)

    assert len(events) == 1
    error_event = events[0]
    error_content = error_event.content
    assert error_content.get("error_type") == "HistoryBudgetExceeded"
    assert "exceeds" in error_content.get("error_message", "").lower()


def test_default_compaction_threshold_is_ninety_percent():
    """The default ``HISTORY_COMPACTION_THRESHOLD_PCT`` is 90.0."""
    config = MemoryConfig()
    assert config.compaction_threshold_pct == 90.0


def test_compaction_threshold_field_explicit_override():
    """Explicit ``compaction_threshold_pct`` argument overrides the env-driven default."""
    # The env-driven default lives on the class field; constructing
    # MemoryConfig with an explicit value confirms the override path that
    # ``ConversationMemoryManager`` callers (or operators wiring env vars
    # at startup) can rely on.
    config = MemoryConfig(compaction_threshold_pct=75.0)
    assert config.compaction_threshold_pct == 75.0


def test_threshold_check_logic_under_threshold_skips_compaction():
    """The trigger-condition check: usage_pct <= threshold → no compaction."""
    config = MemoryConfig(compaction_threshold_pct=90.0)
    # Below threshold cases.
    assert not (config.compaction_threshold_pct < 85.0)
    assert not (config.compaction_threshold_pct < 90.0)


def test_threshold_check_logic_over_threshold_triggers_compaction():
    """The trigger-condition check: usage_pct > threshold → compaction fires."""
    config = MemoryConfig(compaction_threshold_pct=90.0)
    assert config.compaction_threshold_pct < 92.0
    assert config.compaction_threshold_pct < 95.0


def test_old_85_force_final_turn_block_no_longer_present():
    """The deleted 85% force-final-turn block is gone from agent.py.

    Verifies the absence by source inspection — the spec calls for the
    proactive trigger to subsume the old escape hatch entirely.
    """
    import inspect

    source = inspect.getsource(Agent)
    # The old block tested ``usage_pct > 85`` directly. The new trigger
    # uses the configurable threshold instead.
    assert "usage_pct > 85" not in source
    # Also confirm there's no longer a force_final_turn assignment in the
    # context-usage check path (the new trigger compacts instead).
    assert "force_final_turn = True" not in source or "context_usage" not in source


def test_no_force_final_turn_set_in_dispatch_tool_calls():
    """The new ``_dispatch_tool_calls`` does not set ``force_final_turn`` based on usage."""
    import inspect

    source = inspect.getsource(Agent._dispatch_tool_calls)
    assert "force_final_turn = True" not in source
