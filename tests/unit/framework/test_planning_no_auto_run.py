"""``enable_planning=True`` must not auto-run the planning capability.

Planning is driven solely by the LLM through the ``planning`` / ``update_plan``
tools, whose results the tool executor records into conversation history. The
agent must NOT additionally run planning as a forced pre-turn step — that hidden
run was invisible to the turn-loop LLM and minted a duplicate plan on every turn
(and a brand-new plan whenever the user asked to update one).

This pins the control flow: ``_do`` goes straight to the turn loop without
calling ``Agent.plan`` even when planning is enabled.
"""

from types import SimpleNamespace

import pytest

from framework.agents.agent import Agent
from framework.agents.trace_phases import is_trace_phase_event
from framework.execution.runtime_context import RuntimeContext
from framework.models.enums import MessageRole
from framework.models.executable import ExecutionContext
from framework.prompts.templates import PLANNING_DIRECTIVE

pytestmark = [pytest.mark.unit]


async def _run_do_capturing_reminders(
    monkeypatch, *, enable_planning: bool, agent_name: str = "MainAgent", selected_tools: list[str] | None = None
) -> list[str]:
    """Drive ``_do`` past capability resolution with the turn loop stubbed, and
    capture the per-turn reminder blocks resolved onto the run's request context.

    ``MainAgent`` has the planning tool registered (its decorator targets it);
    a non-targeted name does not — the directive is injected only when planning
    is enabled AND the tool is available."""
    agent = Agent(
        name=agent_name,
        llm_service=SimpleNamespace(),
        enable_planning=False,  # config off; the per-request value is the lever under test
        enable_reflection=False,
        max_turns=3,
    )
    context = ExecutionContext(call_id="c1", root_call_id="c1", conversation_history=[])

    async def _passthrough_memory(history, *_args, **_kwargs):
        return history

    async def _stub_turn_loop(self, *, context, run_state):  # noqa: ARG001
        return
        yield

    captured: dict[str, list[str]] = {"reminders": []}
    original_resolve = Agent._resolve_runtime_context_invariants

    def _spy_resolve(self, request_context):
        captured["reminders"] = list(request_context.user_prompt_reminder_blocks) if request_context is not None else []
        return original_resolve(self, request_context)

    agent.memory_manager.manage_conversation_history = _passthrough_memory
    monkeypatch.setattr(Agent, "_run_turn_loop", _stub_turn_loop)
    monkeypatch.setattr(Agent, "_resolve_runtime_context_invariants", _spy_resolve)
    monkeypatch.setattr("framework.agents.agent.fire_and_forget", lambda coro, **_kwargs: coro.close())

    async for _event in agent._do(
        "Build me a feature",
        context,
        max_turns=3,
        enable_planning=enable_planning,
        selected_tools=selected_tools,
        request_context=RuntimeContext(),
    ):
        pass
    return captured["reminders"]


@pytest.mark.asyncio
async def test_enable_planning_injects_directive_reminder(monkeypatch):
    reminders = await _run_do_capturing_reminders(monkeypatch, enable_planning=True)
    assert any(PLANNING_DIRECTIVE in reminder for reminder in reminders), (
        "enabling planning must inject the plan-first directive as a system reminder"
    )


@pytest.mark.asyncio
async def test_planning_disabled_injects_no_directive(monkeypatch):
    reminders = await _run_do_capturing_reminders(monkeypatch, enable_planning=False)
    assert all(PLANNING_DIRECTIVE not in reminder for reminder in reminders), (
        "with planning off, the directive must not be injected"
    )


@pytest.mark.asyncio
async def test_no_directive_when_planning_tool_is_unavailable(monkeypatch):
    # Planning enabled, but the agent isn't a planning-tool target — the directive
    # must not nudge toward a tool the model doesn't have.
    reminders = await _run_do_capturing_reminders(monkeypatch, enable_planning=True, agent_name="UnrelatedAgent")
    assert all(PLANNING_DIRECTIVE not in reminder for reminder in reminders), (
        "the directive must not be injected when the planning tool is unavailable"
    )


@pytest.mark.asyncio
async def test_no_directive_when_selected_tools_exclude_planning(monkeypatch):
    reminders = await _run_do_capturing_reminders(
        monkeypatch,
        enable_planning=True,
        selected_tools=["update_plan"],
    )
    assert all(PLANNING_DIRECTIVE not in reminder for reminder in reminders), (
        "planning guidance must not appear when the resolved tool set cannot create plans"
    )


@pytest.mark.asyncio
async def test_directive_when_selected_planning_expands_to_update_plan(monkeypatch):
    reminders = await _run_do_capturing_reminders(
        monkeypatch,
        enable_planning=True,
        selected_tools=["planning"],
    )
    assert any(PLANNING_DIRECTIVE in reminder for reminder in reminders), (
        "selecting planning should include update_plan and keep the planning reminder valid"
    )


@pytest.mark.asyncio
async def test_enable_planning_does_not_auto_invoke_planning(monkeypatch):
    agent = Agent(
        name="PlanAgent",
        llm_service=SimpleNamespace(),
        enable_planning=True,
        enable_reflection=False,
        max_turns=3,
    )
    # ``conversation_id=None`` keeps the real ``_do`` / ``_prepare_run`` path but
    # skips DB writes (persistence is gated on a conversation id).
    context = ExecutionContext(
        call_id="root_call_1",
        root_call_id="root_call_1",
        conversation_history=[],
    )

    async def _passthrough_memory(history, *_args, **_kwargs):
        return history

    plan_calls: list[int] = []

    async def _spy_plan(self, *_args, **_kwargs):
        plan_calls.append(1)
        yield None

    turn_loop_runs: list[int] = []

    async def _stub_turn_loop(self, *, context, run_state):  # noqa: ARG001
        turn_loop_runs.append(1)
        return
        yield  # mark as async generator

    agent.memory_manager.manage_conversation_history = _passthrough_memory
    monkeypatch.setattr(Agent, "plan", _spy_plan)
    monkeypatch.setattr(Agent, "_run_turn_loop", _stub_turn_loop)
    monkeypatch.setattr("framework.agents.agent.fire_and_forget", lambda coro, **_kwargs: coro.close())

    events = [event async for event in agent._do("Make me a plan", context, max_turns=3, enable_planning=True)]

    assert turn_loop_runs == [1], "the turn loop must run"
    assert plan_calls == [], "planning must not be auto-invoked when enable_planning is True"
    assert [event for event in events if not is_trace_phase_event(event)] == []
    # The user turn is appended; no phantom planning artifact/event precedes the loop.
    assert context.conversation_history[-1] == {"role": MessageRole.USER, "content": "Make me a plan"}
