"""Agent configuration and per-call overrides passed to the LLM boundary."""

from copy import deepcopy
import json
import time
from unittest.mock import AsyncMock

import pytest

from agentflow_core.agents._models import ChatTurnResult, RuntimeContextInvariants, TurnOutcome, TurnState, _RunState
from agentflow_core.agents.agent import Agent
from agentflow_core.agents.sub_agent import SubAgent
from agentflow_core.agents.turn_steps import ModelTurnRequest
from agentflow_core.execution.runtime_context import AgentInvocationMode, RuntimeContext
from agentflow_core.llm.reasoning import ReasoningConfig
from agentflow_core.llm.tenant_model_policy import TenantModelPolicy
from agentflow_core.llm.tenant_resolution import ResolvedTenantModel
from agentflow_core.model_requests.response_formats import strict_json_schema
from agentflow_core.models.call_overrides import LLMCallOverrides
from agentflow_core.models.executable import ExecutionContext
from agentflow_core.tenant_models.model_settings import SUPPORTED_PROVIDER_IDS
from agentflow_core.tools.tool import Tool
from tests.fixtures.agent_chat import model_turn_inputs
from tests.fixtures.nonpersistent_agent import no_prompt_block_sources  # noqa: F401
from tests.fixtures.turn_steps import ScriptedTurnSteps
from tests.utils.mock_services import MockLLMService

pytestmark = [pytest.mark.usefixtures("no_prompt_block_sources")]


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
    async for _ in agent.chat(
        **model_turn_inputs(agent, messages=[{"role": "user", "content": "hi"}], context=context, params=params)
    ):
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
        messages=messages,
        context=context,
        request_context=RuntimeContext(agent_invocation_mode=AgentInvocationMode.DIRECT, memory_enabled=False),
        tools=[],
        system_messages=[{"role": "system", "content": "Agent instructions."}],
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
    assert call["_retry_stream_open"] is False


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

    monkeypatch.setattr("agentflow_core.agents.model_stream.ArtifactMiddleware", _UnexpectedArtifactMiddleware)

    terminal_payloads = []
    async for _event, payload in agent.chat(
        **model_turn_inputs(
            agent,
            messages=[{"role": "user", "content": "hi"}],
            context=context,
            params=LLMCallOverrides(response_format=response_format),
        )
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
    assert call["reasoning_summary"] is None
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
async def test_delegated_sub_agent_per_call_model_reaches_request():
    service = _RecordingLLMService(responses=["ok"])
    sub_agent = SubAgent(
        name="SummarySubAgent",
        llm_service=service,
        llm_config={"model": "openai/gpt-5.4", "temperature": 0.2},
    )

    await _run_chat(sub_agent, depth=1, model="openai/gpt-5.4-mini")

    call = service.create_response_calls[0]
    assert call["model"] == "openai/gpt-5.4-mini"
    assert "model_" + "use_case" not in call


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
            "reasoning": {"mode": "effort", "effort": "high"},
            "top_p": 0.8,
            "frequency_penalty": -0.25,
            "presence_penalty": 0.5,
        },
    )

    await _run_chat(agent)

    call = service.create_response_calls[0]
    assert call["reasoning"] == ReasoningConfig(mode="effort", effort="high")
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
            "reasoning": {"mode": "effort", "effort": "low"},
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
        policy=TenantModelPolicy("platform", SUPPORTED_PROVIDER_IDS, frozenset()),
    )
    context = ExecutionContext(call_id="call_1", root_call_id="call_1")

    async for _event, _payload in agent.chat(
        **model_turn_inputs(
            agent, messages=[{"role": "user", "content": "hi"}], context=context, resolved_tenant_model=resolved_model
        )
    ):
        pass

    call = service.create_response_calls[0]
    assert call["model"] == "openai/gpt-5.4"
    assert call["_resolved_model"] is resolved_model


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_first", [False, True])
async def test_forced_tool_choice_is_consumed_only_after_productive_turn(fail_first):
    async def model_turn(_request: ModelTurnRequest):
        if fail_first and len(steps.model_requests) == 1:
            from agentflow_core.llm.litellm_service import ResponsesPreOutputEOFError

            raise ResponsesPreOutputEOFError("Stream ended before output")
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

    steps = ScriptedTurnSteps(model_turn=model_turn)
    agent = Agent(
        name="ToolChoiceAgent",
        llm_service=_RecordingLLMService(responses=["ok"]),
        llm_config={"model": "openai/gpt-5.4"},
        turn_steps=steps,
    )
    run_state = _RunState(
        request_context=object(),
        executor=object(),
        params=LLMCallOverrides(tool_choice="required"),
        system_messages=[],
        tools=[{"type": "function", "function": {"name": "calculator", "parameters": {}}}],
        injection_invariants=RuntimeContextInvariants(),
        max_turns=3,
        turn_state=TurnState(),
        llmobs_handle=None,
        execution_start=time.perf_counter(),
    )

    context = ExecutionContext(call_id="call_1", root_call_id="call_1")
    outcome = None
    for _ in range(2 if fail_first else 1):
        async for _event, turn_outcome in agent._run_turn(
            context=context,
            run_state=run_state,
            conversation_part_ids_appended_as_continuations=set(),
        ):
            if turn_outcome is not None:
                outcome = turn_outcome
    tool_choices = [request.params.tool_choice for request in steps.model_requests if request.params is not None]
    assert tool_choices == ["required"] * (2 if fail_first else 1)
    assert outcome == TurnOutcome.COMPLETED
    assert run_state.params.tool_choice is None


@pytest.mark.asyncio
async def test_unavailable_explicit_model_is_resolved_through_the_tenant_waterfall(monkeypatch):
    agent = Agent(name="FallbackAgent", llm_service=_RecordingLLMService(), llm_config={"model": "openai/gpt-5.4"})
    resolved = ResolvedTenantModel(
        model="anthropic/claude-sonnet-4-6",
        policy=TenantModelPolicy("platform", SUPPORTED_PROVIDER_IDS, frozenset()),
        was_remapped=True,
    )
    resolver = AsyncMock(return_value=resolved)
    monkeypatch.setattr("agentflow_core.agents.agent_run.resolve_tenant_model", resolver)
    assert await agent.resolve_turn_model("openai/gpt-5.4", response_format=None) is resolved
    assert resolver.await_args.args[1] == "openai/gpt-5.4"
    assert resolver.await_args.kwargs["allow_fallback"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("saved_temperature", [None, 1.9])
async def test_model_fallback_notice_persists_and_streams_one_stable_event(monkeypatch, saved_temperature):
    from types import SimpleNamespace

    agent = Agent(
        name="FallbackAgent",
        llm_service=_RecordingLLMService(),
        llm_config={"model": "openai/gpt-5.4", "temperature": saved_temperature},
    )
    context = ExecutionContext(call_id="fallback_call", root_call_id="fallback_call", conversation_id="conv_1")
    run_state = _RunState(
        request_context=object(),
        executor=object(),
        params=LLMCallOverrides(model="openai/gpt-5.4"),
        system_messages=[],
        tools=[],
        injection_invariants=RuntimeContextInvariants(),
        max_turns=3,
        turn_state=TurnState(),
        llmobs_handle=None,
        execution_start=time.perf_counter(),
        resolved_tenant_model=ResolvedTenantModel(
            model="anthropic/claude-sonnet-4-6",
            policy=TenantModelPolicy("platform", SUPPORTED_PROVIDER_IDS, frozenset()),
            was_remapped=True,
        ),
    )
    persist = AsyncMock(return_value=SimpleNamespace(seq=1000))
    monkeypatch.setattr("agentflow_core.agents.turn_loop.persist_built_system_event", persist)
    monkeypatch.setattr("agentflow_core.agents.turn_loop.adopt_owned_seq_block", AsyncMock())
    agent._unloadable_tool_count = 1
    events = []
    for _ in range(2):
        stream = agent._run_turn_loop(context=context, run_state=run_state)
        unavailable = await anext(stream)
        assert unavailable.content["trigger_type"] == "assigned_tool_unavailable"
        assert unavailable.content["trigger_display"] == "1 assigned tool could not be loaded for this run."
        events.append(await anext(stream))
        if saved_temperature is not None:
            omitted = await anext(stream)
            assert omitted.content["status"] == "model_setting_omitted"
            assert omitted.content["setting"] == "temperature"
            assert "Using the model default" in omitted.content["trigger_display"]
            assert agent.config.llm_config["temperature"] == saved_temperature
        await stream.aclose()
    expected_ids = ["ctx_assigned_tool_unavailable_fallback_call", "ctx_model_fallback_fallback_call"]
    if saved_temperature is not None:
        expected_ids.append("ctx_model_setting_omitted_fallback_call")
    assert [call.kwargs["part_id"] for call in persist.await_args_list] == expected_ids * 2
    for event in events:
        assert event.seq == 1000
        assert event.content == {
            "status": "model_fallback",
            "part_id": "ctx_model_fallback_fallback_call",
            "trigger_type": "model_fallback",
            "trigger_display": "Requested model openai/gpt-5.4 is unavailable. Using anthropic/claude-sonnet-4-6.",
            "system_event_version": 1,
            "requested_model": "openai/gpt-5.4",
            "effective_model": "anthropic/claude-sonnet-4-6",
            "fallback_reason": "model_unavailable",
        }
        assert event.metadata.show_in_timeline is True
        assert event.metadata.additional_data == event.content
    assert persist.await_args.kwargs["event"].extra_metadata["show_in_history"] is False
    assert agent.config.llm_config["model"] == "openai/gpt-5.4"
