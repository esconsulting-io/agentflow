"""``Agent._prepare_run`` emits exactly the turn-setup trace phases that
measure something.

A trace phase costs two ``conversation_parts`` rows, two
``agent_lab_trace_phase_payloads`` rows, and a session from the deliberately
tiny per-tenant pool — so a phase only earns its place if the work it wraps
can actually take time. Everything ``_prepare_run`` records here awaits I/O or
contended work; the LLMObs span open is a synchronous in-process ddtrace call
and remains outside the phase list.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from framework.agents._models import RuntimeContextInvariants
from framework.agents.agent import Agent, _PromptGuardrailError
from framework.execution.runtime_context import RuntimeContext
from framework.models.executable import EventType, ExecutionContext
from framework.services.tenant_llm_service import TenantModelPolicyError, resolve_tenant_model

pytestmark = pytest.mark.unit

_EXPECTED_PHASES = {
    "prepare_request_context",
    "resolve_model_policy",
    "enforce_prompt_guardrails",
    "load_memory_and_response_chain",
    "load_response_chain",
    "manage_conversation_history",
    "build_prompt_and_tools",
    "build_system_messages",
    "resolve_runtime_context_invariants",
}


@pytest.fixture
def prepared_agent(monkeypatch) -> Agent:
    agent = Agent(name="TracePhaseSetupAgent", llm_config={"model": "openai/gpt-5.4"})

    async def _prepare_request_context(request_context, _context):
        return request_context

    async def _guardrails(**_kwargs):
        return SimpleNamespace(prompt_blocking=(), prompt_background=(), response_blocking=())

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


async def _prepare_run_trace_events(agent: Agent, *, model: str | None = None):
    context = ExecutionContext(call_id="setup_call", root_call_id="setup_call")
    run_state = await agent._prepare_run(
        input="hello",
        context=context,
        execution_start=0.0,
        max_turns=None,
        model=model,
        temperature=None,
        max_tokens=None,
        top_p=None,
        frequency_penalty=None,
        presence_penalty=None,
        response_format=None,
        verbosity=None,
        reasoning_summary=None,
        enable_reflection=None,
        selected_tools=None,
        request_context=RuntimeContext(memory_enabled=True),
        history_preloaded=True,
        preloaded_last_response=None,
        last_response_prechecked=True,
        allow_background_cold_start_summary=False,
    )
    return run_state.trace_events


@pytest.mark.parametrize(
    ("configured_model", "override_model", "response_format", "error"),
    [
        (
            "openai/gpt-5.4-mini",
            "anthropic/claude-sonnet-4-6",
            {"type": "json_object"},
            "JSON object",
        ),
        (
            "openai/gpt-5.4-mini",
            "bedrock/anthropic.claude-sonnet-4-20250514-v1:0",
            {"type": "json_object"},
            "JSON object",
        ),
        (
            "anthropic/claude-sonnet-4-6",
            None,
            {"type": "json_object"},
            "JSON object",
        ),
    ],
)
@pytest.mark.asyncio
async def test_prepare_run_rejects_model_incompatible_with_saved_format(
    prepared_agent, monkeypatch, configured_model, override_model, response_format, error
):
    """A model-only chat override must honor the persisted agent format too."""
    prepared_agent.config.llm_config.update(model=configured_model, response_format=response_format)
    monkeypatch.setattr("framework.agents.agent.get_tenant_id", lambda: None)
    monkeypatch.setattr("framework.agents.agent.resolve_tenant_model", resolve_tenant_model)

    with pytest.raises(TenantModelPolicyError, match=error):
        await _prepare_run_trace_events(prepared_agent, model=override_model)


def _phase_events(events, event_type: EventType, phase_name: str):  # noqa: ANN001
    return [
        event
        for event in events
        if event.type == event_type
        and event.metadata is not None
        and event.metadata.additional_data.get("phase_name") == phase_name
    ]


@pytest.mark.asyncio
async def test_prepare_run_traces_every_phase_that_can_block(prepared_agent):
    """Each of these awaits DB, Redis, or (for compaction) a summarizer LLM
    call, so each can be the slow one on a real turn.
    ``manage_conversation_history`` in particular reads 0ms only while
    compaction does not trigger — when it does it is the most expensive step
    of the turn, and it is the parent call_id its compaction sub-phases hang
    off.
    """
    events = await _prepare_run_trace_events(prepared_agent)
    phase_names = {
        event.metadata.additional_data["phase_name"]
        for event in events
        if event.metadata is not None and event.metadata.additional_data.get("trace_phase") is True
    }
    assert phase_names == _EXPECTED_PHASES
    for phase_name in _EXPECTED_PHASES:
        assert len(_phase_events(events, EventType.START, phase_name)) == 1
        assert len(_phase_events(events, EventType.END, phase_name)) == 1
    prompt_guardrail_end = _phase_events(events, EventType.END, "enforce_prompt_guardrails")[0]
    assert prompt_guardrail_end.content["result"] == {"blocking_count": 0, "background_count": 0}


@pytest.mark.asyncio
async def test_prepare_run_resolves_the_tool_catalog_once(prepared_agent, monkeypatch):
    """One catalog resolution per turn, not one before and one after the context build.

    ``_resolve_selected_tool_definitions`` walks every tool definition, resolves
    each provider name, and consults the runtime resource decisions; the MCP
    filter and the name extraction walk the same list again. The only runtime
    context fields any of that reads are ``eval_environment`` and
    ``goal_mode_active``, and ``_prepare_request_context`` returns a copy that
    carries both through untouched — so the second pass could only ever
    reproduce the first.
    """
    resolve_calls: list[object] = []
    filter_calls: list[object] = []

    def _counting_resolve(_selected_tools, *, request_context=None):  # noqa: ANN001
        resolve_calls.append(request_context)
        return []

    def _counting_filter(tools, *, visible_mcp_tool_names):  # noqa: ANN001
        filter_calls.append(visible_mcp_tool_names)
        return tools

    monkeypatch.setattr(prepared_agent, "_resolve_selected_tool_definitions", _counting_resolve)
    monkeypatch.setattr(prepared_agent, "_filter_mcp_tool_definitions_by_name", _counting_filter)

    await _prepare_run_trace_events(prepared_agent)

    assert len(resolve_calls) == 1
    assert len(filter_calls) == 1


@pytest.mark.asyncio
async def test_prepare_request_context_preserves_the_tool_filter_inputs(prepared_agent):
    """The dedup is only safe because the copy keeps what the tool filter reads."""
    request_context = RuntimeContext(memory_enabled=True, eval_environment="fixtures", goal_mode_active=True)

    copied = request_context.copy()

    assert copied.eval_environment == "fixtures"
    assert copied.goal_mode_active is True


@pytest.mark.asyncio
async def test_prompt_guardrail_failure_keeps_its_trace_phase(prepared_agent, monkeypatch):
    async def _fail_guardrails(**_kwargs):
        raise _PromptGuardrailError("PromptGuardrailBlockedError", "blocked")

    monkeypatch.setattr(prepared_agent, "_resolve_and_enforce_prompt_guardrails", _fail_guardrails)
    context = ExecutionContext(call_id="guardrail_call", root_call_id="guardrail_call")

    events = [event async for event in prepared_agent._do("hello", context)]

    phase_events = [
        event
        for event in events
        if event.metadata is not None
        and event.metadata.additional_data.get("phase_name") == "enforce_prompt_guardrails"
    ]
    assert [event.type for event in phase_events] == [EventType.START, EventType.END]
    assert phase_events[-1].content["success"] is False
    assert events[-1].type == EventType.ERROR
