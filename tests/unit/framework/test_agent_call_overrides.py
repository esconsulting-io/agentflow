"""Agent configuration and per-call overrides passed to the LLM boundary."""

from copy import deepcopy
import json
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
from framework.agents.sub_agent import SubAgent
from framework.llm.model_registry import ReasoningConfig
from framework.llm.response_formats import strict_json_schema
from framework.models.executable import ExecutionContext
from framework.services.tenant_llm_service import ResolvedTenantModel, TenantModelPolicy
from framework.tools.tool import Tool
from tests.utils.mock_services import MockLLMService

pytestmark = pytest.mark.unit


class _RecordingLLMService(MockLLMService):
    """MockLLMService that records the kwargs of every create_response call."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.create_response_calls: list[dict] = []

    async def create_response(self, *args, **kwargs):
        self.create_response_calls.append(kwargs)
        return await super().create_response(*args, **kwargs)


async def _run_chat(agent: Agent, *, depth: int = 0, **param_kwargs) -> None:
    context = ExecutionContext(call_id="call_1", root_call_id="call_1", depth=depth)
    params = LLMCallOverrides(**param_kwargs) if param_kwargs else None
    async for _ in agent.chat(messages=[{"role": "user", "content": "hi"}], context=context, params=params):
        pass


@pytest.mark.asyncio
async def test_model_request_projects_display_markers_without_mutating_transcript_or_code_examples():
    marker = '<artifact-marker type="report" id="art_report" stream_status="complete" has_renderable_payload="true" />'
    example = marker
    failed = (
        '<artifact-marker type="report" id="art_failed" stream_status="error" '
        'has_renderable_payload="false" failure_reason="artifact_persistence_failed" />'
    )
    unrenderable = (
        '<artifact-marker type="report" id="art_empty" stream_status="complete" has_renderable_payload="false" />'
    )
    messages = [
        {"role": "user", "content": marker},
        {
            "role": "assistant",
            "content": f"Here is the report. {marker}\nFailed: {failed}\nEmpty: {unrenderable}\nExample: `{example}`",
            "_seq": 2,
        },
        {"role": "user", "content": "Create a new report."},
    ]
    original = deepcopy(messages)
    service = _RecordingLLMService(responses=["ok"])
    agent = Agent(name="ArtifactHistoryAgent", llm_service=service, llm_config={"model": "openai/gpt-5.4"})
    context = ExecutionContext(call_id="call_history", root_call_id="call_history")
    async for _ in agent.chat(
        messages=messages, context=context, system_messages=[{"role": "system", "content": "Agent instructions."}]
    ):
        pass
    sent = service.create_response_calls[0]["messages"]
    assert sent[0] == {"role": "system", "content": "Agent instructions."}
    assert sent[1]["role"] == "system"
    facts = json.loads(sent[1]["content"].splitlines()[-2])
    assert facts == [
        {"artifact_type": "report", "artifact_id": "art_report", "stream_status": "complete", "renderable": "true"},
        {
            "artifact_type": "report",
            "artifact_id": "art_failed",
            "stream_status": "error",
            "renderable": "false",
            "failure_reason": "artifact_persistence_failed",
        },
        {"artifact_type": "report", "artifact_id": "art_empty", "stream_status": "complete", "renderable": "false"},
    ]
    assert sent[2]["content"] == marker
    assert sent[3]["content"] == (
        f'Here is the report. <artifact ref="art_report" />\nFailed: \nEmpty: \nExample: `{example}`'
    )
    assert sent[4]["content"] == "Create a new report."
    assert messages == original


@pytest.mark.asyncio
async def test_agent_llm_config_max_tokens_reaches_request():
    service = _RecordingLLMService(responses=["ok"])
    agent = Agent(
        name="CappedAgent",
        llm_service=service,
        llm_config={"model": "openai/gpt-5.4-mini", "temperature": 0.2, "max_tokens": 2048},
    )

    await _run_chat(agent)

    assert service.create_response_calls[0]["max_tokens"] == 2048


@pytest.mark.asyncio
async def test_per_call_max_tokens_overrides_agent_config():
    service = _RecordingLLMService(responses=["ok"])
    agent = Agent(
        name="CappedAgent",
        llm_service=service,
        llm_config={"model": "openai/gpt-5.4-mini", "temperature": 0.2, "max_tokens": 2048},
    )

    await _run_chat(agent, max_tokens=512)

    assert service.create_response_calls[0]["max_tokens"] == 512


@pytest.mark.asyncio
async def test_agent_without_max_tokens_leaves_the_output_budget_to_the_llm_service():
    service = _RecordingLLMService(responses=["ok"])
    agent = Agent(name="DefaultAgent", llm_service=service, llm_config={"model": "openai/gpt-5.4"})

    assert "max_tokens" not in agent.config.llm_config
    await _run_chat(agent)

    assert service.create_response_calls[0]["max_tokens"] is None


@pytest.mark.asyncio
async def test_response_format_reaches_provider_and_disables_model_fallback():
    service = _RecordingLLMService(responses=['{"answer":"ok"}'])
    agent = Agent(
        name="StructuredAgent",
        llm_service=service,
        llm_config={"model": "openai/gpt-5.4-mini", "temperature": 0.2},
    )
    response_format = strict_json_schema("workflow_response", properties={"answer": {"type": "string"}})

    await _run_chat(agent, response_format=response_format)

    call = service.create_response_calls[0]
    assert call["response_format"] is response_format
    assert call["allow_model_policy_fallback"] is False


@pytest.mark.asyncio
async def test_json_object_response_format_reaches_provider():
    response_format = {"type": "json_object"}
    service = _RecordingLLMService(responses=['{"answer":"ok"}'])
    agent = Agent(
        name="JsonAgent",
        llm_service=service,
        llm_config={"model": "openai/gpt-5.4-mini", "temperature": 0.2},
    )

    await _run_chat(agent, response_format=response_format)

    assert service.create_response_calls[0]["response_format"] is response_format


@pytest.mark.asyncio
async def test_agent_response_format_applies_when_run_has_no_override():
    response_format = strict_json_schema("agent_response", properties={"answer": {"type": "string"}})
    service = _RecordingLLMService(responses=['{"answer":"ok"}'])
    agent = Agent(
        name="StructuredAgent",
        llm_service=service,
        llm_config={
            "model": "openai/gpt-5.4-mini",
            "temperature": 0.2,
            "response_format": response_format,
        },
    )

    context = ExecutionContext(call_id="call_1", root_call_id="call_1")
    async for _ in agent._do("hi", context):
        pass

    assert service.create_response_calls[0]["response_format"] == response_format


@pytest.mark.asyncio
async def test_run_response_format_overrides_agent_response_format():
    agent_response_format = strict_json_schema("agent_response", properties={"answer": {"type": "string"}})
    run_response_format = strict_json_schema("lab_response", properties={"score": {"type": "number"}})
    service = _RecordingLLMService(responses=['{"score":1}'])
    agent = Agent(
        name="StructuredAgent",
        llm_service=service,
        llm_config={
            "model": "openai/gpt-5.4-mini",
            "temperature": 0.2,
            "response_format": agent_response_format,
        },
    )

    await _run_chat(agent, response_format=run_response_format)

    assert service.create_response_calls[0]["response_format"] is run_response_format


@pytest.mark.asyncio
async def test_response_format_bypasses_artifact_markup_processing(monkeypatch):
    content = '{"answer":"<artifact ref=\\"art_1\\" />"}'
    service = _RecordingLLMService(responses=[content])
    agent = Agent(name="StructuredAgent", llm_service=service, llm_config={"model": "openai/gpt-5.4"})
    context = ExecutionContext(
        call_id="call_1",
        root_call_id="call_1",
        conversation_id="conversation_1",
    )
    response_format = strict_json_schema("workflow_response", properties={"answer": {"type": "string"}})

    class _UnexpectedArtifactMiddleware:
        def __init__(self, *_args, **_kwargs):
            raise AssertionError("structured responses must bypass artifact markup processing")

    monkeypatch.setattr("framework.agents.agent.ArtifactMiddleware", _UnexpectedArtifactMiddleware)

    terminal_payloads = []
    async for _event, payload in agent.chat(
        messages=[{"role": "user", "content": "hi"}],
        context=context,
        params=LLMCallOverrides(response_format=response_format),
    ):
        if payload is not None:
            terminal_payloads.append(payload)

    assert [payload.final_response for payload in terminal_payloads] == [content]


@pytest.mark.asyncio
async def test_sub_agent_llm_config_max_tokens_reaches_request():
    service = _RecordingLLMService(responses=["ok"])
    sub_agent = SubAgent(
        name="CappedSubAgent",
        llm_service=service,
        llm_config={"model": "openai/gpt-5.4-mini", "temperature": 0.0, "max_tokens": 4096},
    )

    # Delegated position (depth > 0): the sub-agent runs under a parent.
    await _run_chat(sub_agent, depth=1)

    assert service.create_response_calls[0]["max_tokens"] == 4096
    assert service.create_response_calls[0]["execution_role"] == "sub_agent"
    assert "model_" + "use_case" not in service.create_response_calls[0]


@pytest.mark.asyncio
async def test_per_call_model_and_generation_config_reaches_request():
    service = _RecordingLLMService(responses=["ok"])
    agent = Agent(
        name="SummaryAgent",
        llm_service=service,
        llm_config={"model": "openai/gpt-5.4", "temperature": 0.2},
    )

    await _run_chat(
        agent,
        model="openai/gpt-5.4-mini",
        temperature=0.0,
        max_tokens=1024,
        reasoning_summary=None,
    )

    call = service.create_response_calls[0]
    assert call["model"] == "openai/gpt-5.4-mini"
    assert call["temperature"] == 0.0
    assert call["max_tokens"] == 1024
    # No request or configured reasoning: the per-call model's catalog default.
    assert call["reasoning"] == ReasoningConfig(mode="enabled")
    assert "reasoning_effort" not in call
    assert call["reasoning_summary"] is None
    assert call["execution_role"] == "agent"
    assert "model_" + "use_case" not in call


@pytest.mark.asyncio
async def test_canonical_reasoning_override_reaches_request_without_legacy_duplicate():
    service = _RecordingLLMService(responses=["ok"])
    agent = Agent(
        name="ReasoningAgent",
        llm_service=service,
        llm_config={"model": "openai/gpt-5.4", "temperature": 0.2},
    )

    reasoning = ReasoningConfig(mode="effort", effort="high")
    await _run_chat(agent, reasoning=reasoning)

    call = service.create_response_calls[0]
    assert call["reasoning"] == reasoning
    assert "reasoning_effort" not in call


@pytest.mark.asyncio
async def test_configured_reasoning_visibility_reaches_request_and_per_call_override_wins():
    service = _RecordingLLMService(responses=["ok"])
    agent = Agent(
        name="ReasoningVisibilityAgent",
        llm_service=service,
        llm_config={
            "model": "openai/gpt-5.4",
            "temperature": 0.2,
            "include_reasoning": True,
        },
    )

    await _run_chat(agent)
    await _run_chat(agent, include_reasoning=False)

    assert service.create_response_calls[0]["include_reasoning"] is True
    assert service.create_response_calls[1]["include_reasoning"] is False


@pytest.mark.asyncio
async def test_legacy_reasoning_effort_is_converted_at_agent_do_boundary():
    service = _RecordingLLMService(responses=["ok"])
    agent = Agent(
        name="LegacyReasoningAgent",
        llm_service=service,
        llm_config={"model": "xai/grok-4", "temperature": 0.2},
    )

    context = ExecutionContext(call_id="call_legacy", root_call_id="call_legacy")
    async for _ in agent._do("hi", context, reasoning_effort="high"):
        pass

    call = service.create_response_calls[0]
    assert call["reasoning"] == ReasoningConfig(mode="effort", effort="high")
    assert "reasoning_effort" not in call


@pytest.mark.asyncio
async def test_delegated_sub_agent_per_call_model_keeps_sub_agent_execution_role():
    service = _RecordingLLMService(responses=["ok"])
    sub_agent = SubAgent(
        name="SummarySubAgent",
        llm_service=service,
        llm_config={"model": "openai/gpt-5.4", "temperature": 0.2},
    )

    await _run_chat(sub_agent, depth=1, model="openai/gpt-5.4-mini")

    call = service.create_response_calls[0]
    assert call["model"] == "openai/gpt-5.4-mini"
    assert call["execution_role"] == "sub_agent"
    assert "reasoning_effort" not in call
    assert "model_" + "use_case" not in call


@pytest.mark.asyncio
async def test_sub_agent_as_conversation_root_gets_agent_execution_role():
    """Execution role keys on position: a sub-agent powering the chat as its
    root (depth 0) gets root-agent defaults, not sub-agent defaults."""
    service = _RecordingLLMService(responses=["ok"])
    sub_agent = SubAgent(
        name="RootSubAgent",
        llm_service=service,
        llm_config={"model": "openai/gpt-5.4", "temperature": 0.2},
    )

    await _run_chat(sub_agent)

    assert service.create_response_calls[0]["execution_role"] == "agent"


@pytest.mark.asyncio
async def test_default_agent_request_omits_optional_sampling_overrides():
    service = _RecordingLLMService(responses=["ok"])
    agent = Agent(name="DefaultAgent", llm_service=service, llm_config={"model": "openai/gpt-5.4"})

    await _run_chat(agent)

    call = service.create_response_calls[0]
    assert call["top_p"] is None
    assert call["frequency_penalty"] is None
    assert call["presence_penalty"] is None


@pytest.mark.asyncio
async def test_agent_llm_config_generation_knobs_reach_request():
    service = _RecordingLLMService(responses=["ok"])
    agent = Agent(
        name="TunedAgent",
        llm_service=service,
        llm_config={
            "model": "xai/grok-4",
            "temperature": 0.2,
            "reasoning_effort": "high",
            "top_p": 0.8,
            "frequency_penalty": -0.25,
            "presence_penalty": 0.5,
        },
    )

    await _run_chat(agent)

    call = service.create_response_calls[0]
    assert call["reasoning"] == ReasoningConfig(mode="effort", effort="high")
    assert "reasoning_effort" not in call
    assert call["top_p"] == 0.8
    assert call["frequency_penalty"] == -0.25
    assert call["presence_penalty"] == 0.5


@pytest.mark.asyncio
async def test_per_call_generation_knobs_override_agent_config():
    service = _RecordingLLMService(responses=["ok"])
    agent = Agent(
        name="TunedAgent",
        llm_service=service,
        llm_config={
            "model": "xai/grok-4",
            "temperature": 0.2,
            "reasoning_effort": "low",
            "top_p": 0.8,
            "frequency_penalty": -0.25,
            "presence_penalty": 0.5,
        },
    )

    await _run_chat(
        agent,
        reasoning=ReasoningConfig(mode="effort", effort="medium"),
        top_p=0.3,
        frequency_penalty=0.25,
        presence_penalty=-0.5,
    )

    call = service.create_response_calls[0]
    assert call["reasoning"] == ReasoningConfig(mode="effort", effort="medium")
    assert "reasoning_effort" not in call
    assert call["top_p"] == 0.3
    assert call["frequency_penalty"] == 0.25
    assert call["presence_penalty"] == -0.5


@pytest.mark.asyncio
async def test_tool_choice_uses_provider_facing_tool_name_for_aliased_tools():
    service = _RecordingLLMService(responses=["ok"])
    agent = Agent(name="ToolChoiceAgent", llm_service=service, llm_config={"model": "openai/gpt-5.4"})
    agent.register_tool(
        Tool(
            name="weather lookup",
            description="Lookup weather",
            func=lambda location: {"location": location},
            secure_execution=False,
        )
    )
    provider_tool_name = next(
        definition["function"]["name"]
        for definition in agent.tool_definitions
        if agent.tool_manager.resolve_tool_name(definition["function"]["name"]) == "weather lookup"
    )

    await _run_chat(
        agent,
        tool_choice={"type": "function", "function": {"name": "weather lookup"}},
    )

    call_tool_choice = service.create_response_calls[0]["tool_choice"]
    assert provider_tool_name != "weather lookup"
    assert call_tool_choice == {"type": "function", "function": {"name": provider_tool_name}}


@pytest.mark.asyncio
async def test_pre_resolved_tenant_model_reaches_llm_request():
    service = _RecordingLLMService(responses=["ok"])
    agent = Agent(
        name="ResolvedModelAgent",
        llm_service=service,
        llm_config={"model": "openai/gpt-5.4", "temperature": 0.2},
    )
    resolved_model = ResolvedTenantModel(
        model="openai/gpt-5.4-mini",
        policy=TenantModelPolicy("platform", frozenset(), frozenset()),
    )
    context = ExecutionContext(call_id="call_1", root_call_id="call_1")

    async for _event, _payload in agent.chat(
        messages=[{"role": "user", "content": "hi"}],
        context=context,
        resolved_tenant_model=resolved_model,
    ):
        pass

    call = service.create_response_calls[0]
    assert call["model"] == "openai/gpt-5.4"
    assert call["_resolved_model"] is resolved_model


@pytest.mark.asyncio
async def test_forced_tool_choice_is_consumed_after_first_turn(monkeypatch):
    agent = Agent(
        name="ToolChoiceAgent",
        llm_service=_RecordingLLMService(responses=["ok"]),
        llm_config={"model": "openai/gpt-5.4"},
    )
    calls: list[dict] = []

    async def fake_process_chat_turn(_context: ExecutionContext, **kwargs):
        calls.append(kwargs)
        yield (
            None,
            ChatTurnResult(
                content="done",
                tool_calls=[],
                reasoning="",
                content_start_seq=0,
                reasoning_start_seq=None,
            ),
        )

    monkeypatch.setattr(agent, "_process_chat_turn", fake_process_chat_turn)
    monkeypatch.setattr(agent, "_persist_final_assistant_turn", AsyncMock())
    run_state = _RunState(
        request_context=object(),
        response_chain=object(),
        executor=object(),
        params=LLMCallOverrides(tool_choice="required"),
        system_messages=[],
        tools=[{"type": "function", "function": {"name": "calculator", "parameters": {}}}],
        injection_invariants=RuntimeContextInvariants(),
        max_turns=3,
        max_reflection_attempts=0,
        effective_reflection=False,
        original_user_content="calculate",
        reflection_history=[],
        turn_state=TurnState(),
        llmobs_handle=None,
        execution_start=0.0,
    )

    outcome = None
    async for _event, turn_outcome in agent._run_turn(
        context=ExecutionContext(call_id="call_1", root_call_id="call_1"),
        run_state=run_state,
        conversation_part_ids_appended_as_continuations=set(),
    ):
        if turn_outcome is not None:
            outcome = turn_outcome

    assert outcome == TurnOutcome.COMPLETED
    assert calls[0]["params"].tool_choice == "required"
    assert run_state.params.tool_choice is None
