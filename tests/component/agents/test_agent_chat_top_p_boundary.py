"""Agent Chat coverage for ``top_p`` forwarding at the provider boundary.

``top_p`` is dropped for a model whose effective (tenant-remapped) identity
does not support it, and carried through untouched for one that does. Both
assertions are about the request Agent Chat hands the provider, not about the
context budget that sizes it — see ``test_agent_chat_context_budget.py``.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from agentflow_core.agents.agent import Agent
from agentflow_core.llm.litellm_service import LiteLLMService
from agentflow_core.llm.reasoning import ReasoningConfig
from agentflow_core.llm.tenant_llm_types import ResolvedLiteLLMCredentials
from agentflow_core.llm.tenant_model_policy import TenantModelPolicy
from agentflow_core.llm.tenant_resolution import ResolvedTenantModel
from agentflow_core.models.call_overrides import LLMCallOverrides
from agentflow_core.models.executable import ExecutionContext
from agentflow_core.tenant_models.model_settings import SUPPORTED_PROVIDER_IDS
from tests.fixtures.agent_chat import model_turn_inputs
from tests.fixtures.fake_llm import in_memory_tenant_llm


async def test_agent_chat_omits_top_p_when_unavailable_choice_falls_back_to_unsupported_model(admitted_budget_context):
    service = LiteLLMService()
    requested = "anthropic/claude-sonnet-4-6"
    effective = "anthropic/claude-opus-4-8"
    policy = TenantModelPolicy(
        "platform",
        SUPPORTED_PROVIDER_IDS,
        frozenset(),
        disabled_models=frozenset({requested}),
    )
    assert policy.is_model_enabled(requested) is False
    resolved_model = ResolvedTenantModel(model=effective, policy=policy, was_remapped=True)
    agent = Agent(
        name="TopPBoundaryAgent", llm_service=service, llm_config={"model": requested, "temperature": 1.0}, max_turns=1
    )
    requests = []

    def transport(request):
        requests.append(json.loads(request.content))
        events = [
            {
                "type": "message_start",
                "message": {
                    "id": "msg_1",
                    "model": "claude-opus-4-8",
                    "usage": {"input_tokens": 3, "output_tokens": 0},
                },
            },
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": "ok"}},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 1}},
            {"type": "message_stop"},
        ]
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text="".join(f"data: {json.dumps(event)}\n\n" for event in events),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        with (
            patch.object(service, "create_response", wraps=service.create_response) as agent_request,
            patch("agentflow_core.llm.providers.litellm_transport.shared_request_client", return_value=client),
            patch("agentflow_core.llm.providers.chat.get_shared_http_client", return_value=client),
            in_memory_tenant_llm(
                credentials=ResolvedLiteLLMCredentials(
                    params={"api_key": "native-test-key"},
                    billing_scope_id="native-test-scope",
                    credential_version_id="native-test-version",
                )
            ),
            patch(
                "agentflow_core.llm.billing.dispatch_admission.arm_provider_dispatch_accounting",
                new=AsyncMock(return_value=None),
            ),
            patch("agentflow_core.request_capture.record_llm_request_snapshot", new=AsyncMock()),
            patch(
                "agentflow_core.llm.billing.usage_recording.record_llm_usage_event", new=AsyncMock(return_value=True)
            ),
        ):
            async for _event, _payload in agent.chat(
                **model_turn_inputs(
                    agent,
                    messages=[{"role": "user", "content": "hi"}],
                    context=ExecutionContext(call_id="call_1", root_call_id="call_1"),
                    params=LLMCallOverrides(top_p=0.8),
                    resolved_tenant_model=resolved_model,
                )
            ):
                pass
    request_kwargs = agent_request.await_args.kwargs
    assert request_kwargs["model"] == requested
    assert request_kwargs["top_p"] == 0.8
    assert request_kwargs["_resolved_model"] is resolved_model
    assert len(requests) == 1
    assert requests[0]["model"] == "claude-opus-4-8"
    assert "top_p" not in requests[0]


async def test_agent_chat_forwards_top_p_for_an_affected_openai_responses_model() -> None:
    """Agent Chat must carry an explicit override into the Responses request path."""
    service = LiteLLMService()
    agent = Agent(
        name="OpenAITopPBoundaryAgent",
        llm_service=service,
        llm_config={"model": "openai/gpt-5.5", "temperature": 1.0},
        max_turns=1,
    )
    resolved_model = ResolvedTenantModel(
        model="openai/gpt-5.5",
        policy=TenantModelPolicy("platform", SUPPORTED_PROVIDER_IDS, frozenset()),
    )

    async def provider_stream():
        yield SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content="ok", reasoning_content=None, tool_calls=None),
                )
            ],
            model=resolved_model.model,
        )

    with patch.object(service, "create_response", new=AsyncMock(return_value=provider_stream())) as agent_request:
        async for _event, _payload in agent.chat(
            **model_turn_inputs(
                agent,
                messages=[{"role": "user", "content": "hi"}],
                context=ExecutionContext(call_id="call_openai", root_call_id="call_openai"),
                params=LLMCallOverrides(top_p=0.8),
                resolved_tenant_model=resolved_model,
                system_messages=[],
            )
        ):
            pass

    request_kwargs = agent_request.await_args.kwargs
    assert request_kwargs["model"] == "openai/gpt-5.5"
    assert request_kwargs["top_p"] == 0.8
    assert request_kwargs["_resolved_model"] is resolved_model


async def test_agent_chat_forwards_show_reasoning_to_provider_request() -> None:
    """The persisted showReasoning preference must reach the provider boundary unchanged."""
    service = LiteLLMService()
    agent = Agent(
        name="AnthropicReasoningDisplayAgent",
        llm_service=service,
        llm_config={"model": "anthropic/claude-opus-4-8", "temperature": 1.0},
        max_turns=1,
    )

    async def provider_stream():
        yield SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content="ok", reasoning_content=None, tool_calls=None),
                )
            ],
            model="anthropic/claude-opus-4-8",
        )

    with patch.object(service, "create_response", new=AsyncMock(return_value=provider_stream())) as agent_request:
        async for _event, _payload in agent.chat(
            **model_turn_inputs(
                agent,
                messages=[{"role": "user", "content": "hi"}],
                context=ExecutionContext(call_id="call_reasoning_display", root_call_id="call_reasoning_display"),
                params=LLMCallOverrides(reasoning=ReasoningConfig(mode="effort", effort="high"), show_reasoning=False),
                resolved_tenant_model=ResolvedTenantModel(
                    model="anthropic/claude-opus-4-8",
                    policy=TenantModelPolicy("platform", SUPPORTED_PROVIDER_IDS, frozenset()),
                ),
                system_messages=[],
            )
        ):
            pass

    request_kwargs = agent_request.await_args.kwargs
    assert request_kwargs["reasoning"] == ReasoningConfig(mode="effort", effort="high")
    assert request_kwargs["show_reasoning"] is False
