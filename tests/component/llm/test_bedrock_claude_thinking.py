"""Adaptive thinking for Bedrock Claude Sonnet 5.5.

The registry declares mandatory adaptive reasoning for the Bedrock Claude
route, so an explicit ``reasoning_effort`` is sent for LiteLLM to map to
adaptive thinking, unsupported efforts and disabling are rejected, and
sampling overrides are dropped while thinking is on.

HTTPX MockTransport captures real Converse JSON and AWS-framed stream fixtures; service policy,
the native adapter, signing and the stream wrapper execute together.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
import json
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from framework.llm.capacity import ProviderCapacity
from framework.llm.model_registry import get_model_spec
from framework.llm.providers.reasoning import fold_thinking_delta
from framework.llm.reasoning import ReasoningConfig
from framework.services.tenant_llm_service import ResolvedLiteLLMCredentials
from tests.fixtures.bedrock_events import bedrock_event_frame

BEDROCK_SONNET_5_5 = "bedrock/anthropic.claude-sonnet-5-5"


@pytest.fixture()
def service():
    """Create a LiteLLMService with litellm global config writes suppressed."""
    with patch("framework.llm.providers.litellm_transport.litellm"):
        from framework.llm.litellm_service import LiteLLMService

        svc = LiteLLMService.__new__(LiteLLMService)
        svc.default_model = "openai/gpt-5.4"
        svc.request_timeout = 60
        svc._tenant_llm_service = None
        svc._provider_capacity = ProviderCapacity(1)
        return svc


@asynccontextmanager
async def _native_service_io(*, stream_frames=None):
    captured = []

    async def handle(request):
        captured.append(json.loads(request.content))
        if stream_frames is not None:
            return httpx.Response(
                200, content=b"".join(bedrock_event_frame(name, data) for name, data in stream_frames)
            )
        return httpx.Response(
            200,
            json={
                "output": {"message": {"role": "assistant", "content": [{"text": "hi"}]}},
                "stopReason": "end_turn",
                "usage": {"inputTokens": 10, "outputTokens": 5, "totalTokens": 15},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        with (
            patch("framework.llm.providers.chat.get_shared_http_client", return_value=client),
            patch("framework.llm.providers.litellm_transport.shared_request_client", return_value=None),
            patch(
                "framework.llm.litellm_service.resolve_tenant_litellm_credentials",
                new=AsyncMock(
                    return_value=ResolvedLiteLLMCredentials(
                        params={"aws_region_name": "us-east-1", "api_key": "fictional-test-bearer"},
                        billing_scope_id="protocol-provider",
                        credential_version_id="protocol-credential",
                    )
                ),
            ),
            patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
            patch("framework.llm.litellm_service.finish_llm_span"),
            patch("framework.billing.usage_recording.record_llm_usage_event", new=AsyncMock()),
            patch("framework.llm.litellm_service._emit_llm_histograms_async"),
            patch("framework.observability.tracing.start_span"),
            patch("framework.observability.metrics.MetricsClient.get"),
        ):
            yield captured


async def _complete_and_capture_params(service, *, model: str, **kwargs) -> dict:
    """Exercise service capability decisions and capture the actual native Converse wire request."""
    async with _native_service_io() as captured:
        await service.create_chat_completion(
            messages=[{"role": "user", "content": "hi"}], model=model, stream=False, **kwargs
        )
    assert len(captured) == 1
    return captured[0]


@pytest.mark.parametrize("effort", ["low", "medium", "high", "xhigh", "max"])
async def test_thinking_effort_sent_and_sampling_params_dropped(service, effort):
    params = await _complete_and_capture_params(
        service,
        model=BEDROCK_SONNET_5_5,
        temperature=0.7,
        top_p=0.9,
        max_tokens=8192,
        reasoning=ReasoningConfig.from_effort(effort),
    )
    assert params["additionalModelRequestFields"]["thinking"] == {"type": "adaptive"}
    assert params["outputConfig"]["effort"] == effort
    # Anthropic rejects sampling overrides alongside extended thinking.
    assert "temperature" not in params["inferenceConfig"]
    assert "topP" not in params["inferenceConfig"]


async def test_mandatory_thinking_rejects_disabling(service):
    spec = get_model_spec(BEDROCK_SONNET_5_5)
    assert spec is not None
    assert spec.reasoning.state == "mandatory"
    assert spec.thinking_mechanism == "adaptive"
    with pytest.raises(ValueError):
        await service.create_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            model=BEDROCK_SONNET_5_5,
            stream=False,
            reasoning=ReasoningConfig.from_effort("none"),
        )


async def test_unsupported_effort_raises_value_error(service):
    with pytest.raises(ValueError, match="reasoning effort must be one of"):
        await service.create_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            model=BEDROCK_SONNET_5_5,
            stream=False,
            reasoning=ReasoningConfig.from_effort("bogus"),
        )


async def test_streaming_thinking_deltas_fold_into_signed_blocks(service):
    """End-to-end: a Bedrock Claude stream carrying thinking deltas.

    Asserts (a) reasoning_content and thinking_blocks survive the stream
    wrapper and fold into a signed block, (b) public text carries no
    thinking, (c) the request enabled thinking and dropped temperature.
    """

    frames = [
        ("messageStart", {"role": "assistant"}),
        (
            "contentBlockDelta",
            {"contentBlockIndex": 0, "delta": {"reasoningContent": {"text": "Let me reason about Salesforce data."}}},
        ),
        ("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"reasoningContent": {"signature": "sig_abc"}}}),
        ("contentBlockDelta", {"contentBlockIndex": 1, "delta": {"text": "Here is the answer."}}),
        ("messageStop", {"stopReason": "end_turn"}),
        ("metadata", {"usage": {"inputTokens": 10, "outputTokens": 5, "totalTokens": 15}}),
    ]
    async with _native_service_io(stream_frames=frames) as captured:
        stream = await service.create_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            model=BEDROCK_SONNET_5_5,
            temperature=0.7,
            max_tokens=8192,
            stream=True,
            reasoning=ReasoningConfig.from_effort("low"),
        )

        public_text: list[str] = []
        reasoning_text: list[str] = []
        thinking_buffer: list[dict] = []
        pending_text: list[str] = []
        async for chunk in stream:
            for choice in getattr(chunk, "choices", []) or []:
                delta = getattr(choice, "delta", None)
                if delta is None:
                    continue
                if isinstance(getattr(delta, "content", None), str):
                    public_text.append(delta.content)
                if isinstance(getattr(delta, "reasoning_content", None), str):
                    reasoning_text.append(delta.reasoning_content)
                # Mirrors the agent loop's per-delta folding.
                fold_thinking_delta(
                    getattr(delta, "thinking_blocks", None),
                    pending_text=pending_text,
                    buffer=thinking_buffer,
                )

        request_params = captured[0]

    # (c) request enabled native thinking with no conflicting sampling params
    assert request_params["additionalModelRequestFields"]["thinking"] == {"type": "adaptive"}
    assert "temperature" not in request_params["inferenceConfig"]
    assert "topP" not in request_params["inferenceConfig"]

    # (a) reasoning_content and thinking_blocks populate
    assert "".join(reasoning_text) == "Let me reason about Salesforce data."
    assert thinking_buffer == [
        {
            "type": "thinking",
            "thinking": "Let me reason about Salesforce data.",
            "signature": "sig_abc",
        }
    ]
    assert pending_text == []

    # (b) public text contains no thinking
    assert "".join(public_text) == "Here is the answer."
