"""``Agent._prepare_run`` emits exactly the turn-setup trace phases that
measure something.

A trace phase costs two ``conversation_parts`` rows, two
``agent_lab_trace_phase_payloads`` rows, and a session from the deliberately
tiny per-tenant pool — so a phase only earns its place if the work it wraps
can actually take time. Everything ``_prepare_run`` records here awaits I/O or
contended work; the LLMObs span open it also performs is a synchronous
in-process ddtrace call that is 0ms by construction, so it is deliberately
*not* a phase.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from framework.agents._models import RuntimeContextInvariants
from framework.agents.agent import Agent
from framework.execution.runtime_context import RuntimeContext
from framework.models.executable import ExecutionContext

pytestmark = pytest.mark.unit

_EXPECTED_PHASES = {
    "prepare_request_context",
    "resolve_model_policy",
    "load_memory_and_response_chain",
    "load_response_chain",
    "manage_conversation_history",
    "build_prompt_and_tools",
    "build_system_messages",
    "resolve_runtime_context_invariants",
}


@pytest.fixture
def prepared_agent(monkeypatch) -> Agent:
    agent = Agent(name="TracePhaseSetupAgent")

    async def _prepare_request_context(request_context, _context):
        return request_context

    async def _guardrails(**_kwargs):
        return SimpleNamespace(prompt_blocking=(), response_blocking=())

    async def _resolve_tenant_model(*_args, **_kwargs):
        return SimpleNamespace(model=agent.config.llm_config["model"], fallback_reason=None)

    async def _load(_self, **_kwargs):
        return None

    async def _manage_conversation_history(history, **_kwargs):
        return history

    monkeypatch.setattr(agent, "_resolve_selected_tool_definitions", lambda *_a, **_k: [])
    monkeypatch.setattr(agent, "_prepare_request_context", _prepare_request_context)
    monkeypatch.setattr(agent, "_resolve_and_enforce_prompt_guardrails", _guardrails)
    monkeypatch.setattr(agent, "_build_system_messages", lambda **_kwargs: [])
    monkeypatch.setattr(
        agent,
        "_resolve_runtime_context_invariants",
        lambda _request_context: RuntimeContextInvariants(),
    )
    monkeypatch.setattr(agent.memory_manager, "manage_conversation_history", _manage_conversation_history)
    monkeypatch.setattr("framework.agents.agent.resolve_tenant_model", _resolve_tenant_model)
    monkeypatch.setattr("framework.agents.agent.ResponseChainManager.load", _load)
    monkeypatch.setattr("framework.agents.agent.start_llmobs_span", lambda *_a, **_k: None)
    return agent


async def _prepare_run_phase_names(agent: Agent) -> set[str]:
    context = ExecutionContext(call_id="setup_call", root_call_id="setup_call")
    run_state = await agent._prepare_run(
        input="hello",
        context=context,
        execution_start=0.0,
        max_turns=None,
        model=None,
        temperature=None,
        max_tokens=None,
        top_p=None,
        frequency_penalty=None,
        presence_penalty=None,
        response_format=None,
        verbosity=None,
        reasoning_effort=None,
        reasoning_summary=None,
        enable_reflection=None,
        selected_tools=None,
        mcp_use_user_credential=None,
        request_context=RuntimeContext(),
        history_preloaded=True,
        preloaded_last_response=None,
        last_response_prechecked=True,
        allow_background_cold_start_summary=False,
    )
    names: set[str] = set()
    for event in run_state.trace_events:
        additional: dict[str, Any] = event.metadata.additional_data
        if additional.get("trace_phase") is True:
            names.add(additional["phase_name"])
    return names


@pytest.mark.asyncio
async def test_prepare_run_traces_every_phase_that_can_block(prepared_agent):
    """Each of these awaits DB, Redis, or (for compaction) a summarizer LLM
    call, so each can be the slow one on a real turn.
    ``manage_conversation_history`` in particular reads 0ms only while
    compaction does not trigger — when it does it is the most expensive step
    of the turn, and it is the parent call_id its compaction sub-phases hang
    off.
    """
    assert await _prepare_run_phase_names(prepared_agent) == _EXPECTED_PHASES


@pytest.mark.asyncio
async def test_prepare_run_does_not_trace_the_synchronous_llmobs_span_open(prepared_agent):
    """``start_llmobs_span`` is an in-process ddtrace call with no I/O and no
    await, so it is 0ms by construction. Recording it wrote two trace rows per
    agent run to measure nothing.
    """
    assert "start_agent_observability" not in await _prepare_run_phase_names(prepared_agent)
