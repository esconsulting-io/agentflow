"""Tests for the unified single-pass proactive context-window compaction.

After every LLM call the provider-reported ``context_usage_percentage`` is
written to the ExecutionContext. The tool turn's single history-management
pass lives in ``ToolExecutor.execute`` (``manage_conversation_history``).
That pass reads the metric and, when it crosses
``HISTORY_COMPACTION_THRESHOLD_PCT`` (default 90%), emits a visible progress
delta and routes the summary through the background-first path — instead of
a count-based prune followed by a second, redundant synchronous compaction
pass back in ``_dispatch_tool_calls``.

These tests pin:
  * exactly ONE history-management invocation per tool turn (not two),
  * the threshold path threads ``allow_background_cold_start=True`` and
    ``trigger_reason="context_usage_threshold"`` without forcing a synchronous
    refresh,
  * the below-threshold path stays count-based (no force, no trigger),
  * ``HistoryBudgetExceeded`` from that single pass emits a user-facing
    error event AND re-raises,
  * sub-agent vs main-agent checkpoint scoping is preserved,
  * the second pass / ``_compact_history_now`` are gone from ``Agent``.
"""

import asyncio
from collections.abc import Callable
import inspect
import json
from typing import Any

import pytest

from framework.agents._models import LLMCallOverrides
from framework.agents.agent import Agent
from framework.agents.conversation_memory import (
    ConversationMemoryManager,
    HistoryBudgetExceeded,
    MemoryConfig,
)
from framework.agents.message_seq import SEQ_KEY, message_seq
from framework.agents.tool_executor import ToolExecutor
from framework.models.enums import ExecutionType
from framework.models.executable import Event, EventType, ExecutionContext
from framework.utils.kwargs_utils import build_call_id

pytestmark = pytest.mark.unit


class _CapturingMemoryManager:
    """Records every ``manage_conversation_history`` call; returns history
    unchanged so the executor's history dicts (with ``_seq``) flow through."""

    def __init__(
        self,
        *,
        raise_budget: HistoryBudgetExceeded | None = None,
        background_schedules: bool = True,
    ):
        self.config = MemoryConfig()
        self.calls: list[dict[str, object]] = []
        self._raise_budget = raise_budget
        self._background_schedules = background_schedules

    async def manage_conversation_history(
        self,
        history: list[dict[str, Any]],
        *,
        conversation_id: str | None = None,
        persist_checkpoint: bool = True,
        checkpoint_scope_key: str | None = None,
        force_refresh_summary: bool = False,
        allow_background_cold_start: bool = False,
        summarize_even_if_under_limit: bool = False,
        allow_background_checkpoint_refresh: bool = True,
        parent_call_id: str | None = None,
        root_call_id: str | None = None,
        active_model: str | None = None,
        trigger_reason: str | None = None,
        on_background_summarization_scheduled: Callable[[], None] | None = None,
        trace_recorder: Any | None = None,
        trace_parent_call_id: str | None = None,
    ) -> list[dict[str, Any]]:
        self.calls.append(
            {
                "history_len": len(history),
                "conversation_id": conversation_id,
                "seqs": [message_seq(m) for m in history],
                "persist_checkpoint": persist_checkpoint,
                "checkpoint_scope_key": checkpoint_scope_key,
                "force_refresh_summary": force_refresh_summary,
                "allow_background_cold_start": allow_background_cold_start,
                "parent_call_id": parent_call_id,
                "root_call_id": root_call_id,
                "active_model": active_model,
                "trigger_reason": trigger_reason,
                "has_background_schedule_callback": on_background_summarization_scheduled is not None,
                "has_trace_recorder": trace_recorder is not None,
                "trace_parent_call_id": trace_parent_call_id,
            }
        )
        if self._raise_budget is not None:
            raise self._raise_budget
        if (
            self._background_schedules
            and allow_background_cold_start
            and on_background_summarization_scheduled is not None
        ):
            on_background_summarization_scheduled()
        return history


def test_capturing_memory_manager_matches_real_manage_history_contract():
    real = inspect.signature(ConversationMemoryManager.manage_conversation_history)
    fake = inspect.signature(_CapturingMemoryManager.manage_conversation_history)

    assert "allow_background_checkpoint_refresh" in real.parameters
    assert "on_background_summarization_scheduled" in real.parameters
    assert list(fake.parameters) == list(real.parameters)
    for name, real_param in real.parameters.items():
        fake_param = fake.parameters[name]
        assert fake_param.kind == real_param.kind
        assert fake_param.default == real_param.default
        assert fake_param.annotation == real_param.annotation
    assert fake.return_annotation == real.return_annotation


class _ConfigThatFailsOnThresholdAccess:
    @property
    def compaction_threshold_pct(self):
        raise AssertionError("threshold config must not be read without a usage metric")


class _EchoTool:
    id = "tool_echo"
    name = "echo"
    role = ExecutionType.TOOL

    def get_display_metadata(self):
        return {}

    def run(self, **kwargs):
        async def _events():
            yield Event.end(call_id=kwargs["call_id"], result={"ok": True})

        return _events()


class _EchoToolManager:
    def __init__(self) -> None:
        self.agent_name = "stub"
        self._tool = _EchoTool()

    def get_tool(self, _name: str):
        return self._tool

    def resolve_tool_name(self, name: str) -> str:
        return name

    def has_approval_override(self, _name: str) -> bool:
        return False


def _make_context(
    *,
    usage_pct: float | None,
    parent_call_id: str | None = None,
) -> ExecutionContext:
    ctx = ExecutionContext(
        call_id=build_call_id("agent"),
        parent_call_id=parent_call_id,
        root_call_id=parent_call_id or "root",
        conversation_id="conv_compaction_trigger",
        message_id="m1",
        conversation_history=[
            {"role": "system", "content": "system", SEQ_KEY: 1},
            {"role": "user", "content": "u1", SEQ_KEY: 2},
            {"role": "assistant", "content": "a1", SEQ_KEY: 3},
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


def _tool_call() -> dict:
    return {
        "id": "call_echo",
        "type": "function",
        "function": {"name": "echo", "arguments": json.dumps({})},
    }


async def _drain_executor(
    memory: _CapturingMemoryManager,
    context: ExecutionContext,
    *,
    model: str | None = None,
    agent_state_scope_key: str | None = None,
) -> list[Event]:
    executor = ToolExecutor(
        tool_manager=_EchoToolManager(),  # type: ignore[arg-type]
        memory_manager=memory,  # type: ignore[arg-type]
        agent_name="TestAgent",
        agent_state_scope_key=agent_state_scope_key,
    )
    events: list[Event] = []
    async for ev in executor.execute(tool_calls=[_tool_call()], context=context, params=LLMCallOverrides(model=model)):
        events.append(ev)
    return events


@pytest.mark.asyncio
async def test_over_threshold_uses_background_compaction_in_single_pass():
    """A tool turn over the compaction threshold runs history-management
    exactly ONCE with background cold-start + the threshold trigger."""
    memory = _CapturingMemoryManager()
    context = _make_context(usage_pct=92.0)

    events = await _drain_executor(memory, context)

    assert len(memory.calls) == 1, "history-management must run exactly once per tool turn"
    call = memory.calls[0]
    assert call["force_refresh_summary"] is False
    assert call["allow_background_cold_start"] is True
    assert call["trigger_reason"] == "context_usage_threshold"
    progress_events = [
        ev
        for ev in events
        if ev.type == EventType.DELTA
        and isinstance(ev.content, dict)
        and ev.content.get("type") == "tool_progress"
        and ev.content.get("phase") == "context_compaction"
    ]
    assert progress_events
    assert progress_events[-1].content["status"] == "Summarizing earlier context in the background"
    # Main agent (no parent) persists its checkpoint.
    assert call["persist_checkpoint"] is True
    assert call["parent_call_id"] is None
    # seq invariant: the rebuilt history messages carried their ``_seq`` into
    # the manager in lock-step with history (one entry per message).
    assert len(call["seqs"]) == call["history_len"]
    # The original three messages kept their stamped seqs.
    assert call["seqs"][:3] == [1, 2, 3]


@pytest.mark.asyncio
async def test_over_threshold_progress_waits_for_background_schedule_confirmation():
    memory = _CapturingMemoryManager(background_schedules=False)
    context = _make_context(usage_pct=92.0)

    events = await _drain_executor(memory, context)

    assert len(memory.calls) == 1
    call = memory.calls[0]
    assert call["allow_background_cold_start"] is True
    assert call["has_background_schedule_callback"] is True
    progress_events = [
        ev
        for ev in events
        if ev.type == EventType.DELTA
        and isinstance(ev.content, dict)
        and ev.content.get("type") == "tool_progress"
        and ev.content.get("phase") == "context_compaction"
    ]
    assert len(progress_events) == 1
    assert progress_events[0].content["status"] == "Context compaction completed in the current turn"


@pytest.mark.asyncio
async def test_under_threshold_stays_count_based_single_pass():
    """Below the threshold the single pass stays count-based: no forced
    refresh, no threshold trigger — and still exactly one invocation."""
    memory = _CapturingMemoryManager()
    context = _make_context(usage_pct=50.0)

    events = await _drain_executor(memory, context)

    assert len(memory.calls) == 1
    call = memory.calls[0]
    assert call["force_refresh_summary"] is False
    assert call["allow_background_cold_start"] is False
    assert call["trigger_reason"] is None
    assert not [
        ev
        for ev in events
        if ev.type == EventType.DELTA
        and isinstance(ev.content, dict)
        and ev.content.get("phase") == "context_compaction"
    ]


@pytest.mark.asyncio
async def test_no_usage_metric_stays_count_based_single_pass():
    """With no recorded usage metric the single pass is count-based and the
    threshold config is never consulted (no usage signal to compare)."""
    memory = _CapturingMemoryManager()
    memory.config = _ConfigThatFailsOnThresholdAccess()
    context = _make_context(usage_pct=None)

    await _drain_executor(memory, context)

    assert len(memory.calls) == 1
    call = memory.calls[0]
    assert call["force_refresh_summary"] is False
    assert call["allow_background_cold_start"] is False
    assert call["trigger_reason"] is None


@pytest.mark.asyncio
async def test_context_active_model_threads_to_history_manager():
    """The executor falls back to the context-pinned model when the tool turn
    has no explicit model override."""
    memory = _CapturingMemoryManager()
    context = _make_context(usage_pct=92.0)
    context.active_model = "openai/gpt-5.4"

    await _drain_executor(memory, context)

    assert memory.calls[0]["active_model"] == "openai/gpt-5.4"


@pytest.mark.asyncio
async def test_execute_model_override_takes_precedence_over_context_model():
    """Explicit per-execute model overrides still win over context.active_model."""
    memory = _CapturingMemoryManager()
    context = _make_context(usage_pct=92.0)
    context.active_model = "openai/gpt-5.4"

    await _drain_executor(memory, context, model="openai/gpt-5.4-mini")

    assert memory.calls[0]["active_model"] == "openai/gpt-5.4-mini"


@pytest.mark.asyncio
async def test_sub_agent_scoping_preserved_over_threshold():
    """Sub-agent tool turn over threshold persists to its scoped checkpoint
    and scopes the compaction event under the sub-agent's call_id."""
    memory = _CapturingMemoryManager()
    context = _make_context(usage_pct=92.0, parent_call_id="parent_call_xyz")

    await _drain_executor(memory, context, agent_state_scope_key="scope_sub_agent")

    assert len(memory.calls) == 1
    call = memory.calls[0]
    assert call["force_refresh_summary"] is False
    assert call["allow_background_cold_start"] is True
    assert call["persist_checkpoint"] is True
    assert call["checkpoint_scope_key"] == "scope_sub_agent"
    assert call["parent_call_id"] == context.call_id
    assert call["root_call_id"] == context.root_call_id


@pytest.mark.asyncio
async def test_history_budget_exceeded_emits_error_event_and_reraises():
    """When the single pass raises ``HistoryBudgetExceeded``, the executor
    yields a user-facing error event AND re-raises so the outer turn loop
    unwinds cleanly (the semantics the deleted ``_compact_history_now``
    used to provide)."""
    err = HistoryBudgetExceeded(message_tokens=50_000, budget_tokens=4_000, model="openai/gpt-5.4")
    memory = _CapturingMemoryManager(raise_budget=err)
    context = _make_context(usage_pct=92.0)

    events: list[Event] = []
    with pytest.raises(HistoryBudgetExceeded):
        await _drain_executor_collect(memory, context, events)

    error_events = [ev for ev in events if ev.type == EventType.ERROR]
    assert error_events, "expected a user-facing Event.error before re-raise"
    err_ev = error_events[-1]
    assert err_ev.content.get("error_type") == "HistoryBudgetExceeded"
    assert "exceeds" in err_ev.content.get("error_message", "").lower()
    # The threshold pass still ran exactly once before failing.
    assert len(memory.calls) == 1
    assert memory.calls[0]["force_refresh_summary"] is False
    assert memory.calls[0]["allow_background_cold_start"] is True


@pytest.mark.asyncio
async def test_history_budget_exceeded_from_count_prune_emits_error_event_and_reraises():
    """Count-based history failures also surface a user-facing error event."""
    err = HistoryBudgetExceeded(message_tokens=50_000, budget_tokens=4_000, model="openai/gpt-5.4")
    memory = _CapturingMemoryManager(raise_budget=err)
    context = _make_context(usage_pct=None)

    events: list[Event] = []
    with pytest.raises(HistoryBudgetExceeded):
        await _drain_executor_collect(memory, context, events)

    error_events = [ev for ev in events if ev.type == EventType.ERROR]
    assert error_events, "expected a user-facing Event.error before re-raise"
    assert error_events[-1].content.get("error_type") == "HistoryBudgetExceeded"
    assert len(memory.calls) == 1
    assert memory.calls[0]["force_refresh_summary"] is False


@pytest.mark.asyncio
async def test_cancelled_context_skips_history_management_pass():
    """Cancellation after tool execution skips threshold compaction work."""
    memory = _CapturingMemoryManager()
    context = _make_context(usage_pct=92.0)
    context.cancellation_token = asyncio.Event()
    context.cancellation_token.set()

    await _drain_executor(memory, context)

    assert memory.calls == []


async def _drain_executor_collect(
    memory: _CapturingMemoryManager,
    context: ExecutionContext,
    sink: list[Event],
) -> None:
    executor = ToolExecutor(
        tool_manager=_EchoToolManager(),  # type: ignore[arg-type]
        memory_manager=memory,  # type: ignore[arg-type]
        agent_name="TestAgent",
    )
    async for ev in executor.execute(tool_calls=[_tool_call()], context=context):
        sink.append(ev)


def test_default_compaction_threshold_is_ninety_percent():
    """The default ``HISTORY_COMPACTION_THRESHOLD_PCT`` is 90.0."""
    assert MemoryConfig().compaction_threshold_pct == 90.0


def test_compaction_threshold_field_explicit_override():
    """Explicit ``compaction_threshold_pct`` argument overrides the
    env-driven class default."""
    assert MemoryConfig(compaction_threshold_pct=75.0).compaction_threshold_pct == 75.0


def test_redundant_second_pass_removed_from_agent():
    """The redundant second history-management pass and the
    ``_compact_history_now`` helper are gone from ``Agent``.

    Source inspection: the unified pass lives in ``ToolExecutor``; nothing
    in ``Agent`` should re-enter ``manage_conversation_history`` with a
    forced refresh after the executor returns.
    """
    assert not hasattr(Agent, "_compact_history_now")
    dispatch_src = inspect.getsource(Agent._dispatch_tool_calls)
    assert "_compact_history_now" not in dispatch_src
    assert "force_refresh_summary" not in dispatch_src
    # The old 85% force-final-turn escape hatch must also stay gone.
    agent_src = inspect.getsource(Agent)
    assert "usage_pct > 85" not in agent_src


def test_single_history_management_pass_in_tool_executor():
    """The unified pass threads the threshold signal into ToolExecutor's
    single ``manage_conversation_history`` call (source inspection)."""
    src = inspect.getsource(ToolExecutor.execute)
    # Exactly one manage_conversation_history call in the executor path.
    assert src.count("manage_conversation_history(") == 1
    assert "context_usage_threshold" in src
    expected_call_arg = "allow_background_cold_start=proactive_compaction"
    assert expected_call_arg in src
    assert "on_background_summarization_scheduled=" in src
    assert "_mark_background_compaction_scheduled if proactive_compaction else None" in src
    assert "Proactive compaction did not schedule a background summary" in src
