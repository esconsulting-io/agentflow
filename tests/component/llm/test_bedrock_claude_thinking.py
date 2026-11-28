"""Adaptive thinking for Bedrock Claude Sonnet 5.5.

The registry declares mandatory adaptive reasoning for the Bedrock Claude
route, so an explicit ``reasoning_effort`` is sent for LiteLLM to map to
adaptive thinking, unsupported efforts and disabling are rejected, and
sampling overrides are dropped while thinking is on.

Only ``litellm.acompletion`` is mocked; param assembly, the registry mapping,
and the stream wrapper are exercised for real.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from framework.llm.litellm_service import fold_thinking_delta
from framework.llm.model_registry import get_model_spec
from framework.llm.reasoning import ReasoningConfig

pytestmark = [
    pytest.mark.core,
    pytest.mark.unit,
]

BEDROCK_SONNET_5_5 = "bedrock/anthropic.claude-sonnet-5-5"


@pytest.fixture()
def service():
    """Create a LiteLLMService with litellm global config writes suppressed."""
    with patch("framework.llm.litellm_service.litellm"):
        from framework.llm.litellm_service import LiteLLMService

        svc = LiteLLMService.__new__(LiteLLMService)
        svc.default_model = "openai/gpt-5.4"
        svc.request_timeout = 60
        svc.enable_token_counting = True
        svc.enable_cost_tracking = False
        svc._tenant_llm_service = None
        svc._llm_semaphore = asyncio.BoundedSemaphore(1)
        return svc


async def _complete_and_capture_params(service, *, model: str, **kwargs) -> dict:
    """Run a non-stream completion against a mocked acompletion; return its kwargs."""
    fake_response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="hi", tool_calls=None))],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
    )

    with (
        patch("framework.llm.litellm_service.litellm") as mock_litellm,
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.llm.litellm_service.record_llm_usage_event", new_callable=AsyncMock),
        patch("framework.llm.litellm_service._emit_llm_histograms_async"),
        patch("framework.observability.tracing.start_span"),
        patch("framework.observability.metrics.MetricsClient.get"),
    ):
        mock_litellm.acompletion = AsyncMock(return_value=fake_response)
        await service.create_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            model=model,
            stream=False,
            **kwargs,
        )
        return mock_litellm.acompletion.call_args.kwargs


@pytest.mark.asyncio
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
    # LiteLLM maps the effort to adaptive thinking plus ``output_config.effort``.
    assert params["reasoning_effort"] == effort
    assert "thinking" not in params
    # Anthropic rejects sampling overrides alongside extended thinking.
    assert "temperature" not in params
    assert "top_p" not in params


@pytest.mark.asyncio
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


@pytest.mark.asyncio
async def test_unsupported_effort_raises_value_error(service):
    with pytest.raises(ValueError, match="reasoning effort must be one of"):
        await service.create_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            model=BEDROCK_SONNET_5_5,
            stream=False,
            reasoning=ReasoningConfig.from_effort("bogus"),
        )


@pytest.mark.asyncio
async def test_streaming_thinking_deltas_fold_into_signed_blocks(service):
    """End-to-end: a Bedrock Claude stream carrying thinking deltas.

    Asserts (a) reasoning_content and thinking_blocks survive the stream
    wrapper and fold into a signed block, (b) public text carries no
    thinking, (c) the request enabled thinking and dropped temperature.
    """

    async def _fake_stream():
        yield SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(
                        content=None,
                        reasoning_content="Let me reason about Salesforce data.",
                        tool_calls=None,
                        thinking_blocks=[{"type": "thinking", "thinking": "Let me reason about Salesforce data."}],
                    ),
                    finish_reason=None,
                )
            ]
        )
        yield SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(
                        content=None,
                        reasoning_content=None,
                        tool_calls=None,
                        thinking_blocks=[{"type": "thinking", "thinking": "", "signature": "sig_abc"}],
                    ),
                    finish_reason=None,
                )
            ]
        )
        yield SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(
                        content="Here is the answer.",
                        reasoning_content=None,
                        tool_calls=None,
                    ),
                    finish_reason="stop",
                )
            ],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
        )

    with (
        patch("framework.llm.litellm_service.litellm") as mock_litellm,
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.llm.litellm_service.build_output_data", return_value=[]),
        patch("framework.llm.litellm_service.record_llm_usage_event", new_callable=AsyncMock),
        patch("framework.llm.litellm_service._emit_llm_histograms_async"),
        patch("framework.observability.tracing.start_span"),
        patch("framework.observability.metrics.MetricsClient.get"),
    ):
        mock_litellm.acompletion = AsyncMock(return_value=_fake_stream())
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

        request_params = mock_litellm.acompletion.call_args.kwargs

    # (c) request enabled native thinking with no conflicting sampling params
    assert request_params["reasoning_effort"] == "low"
    assert "temperature" not in request_params
    assert "top_p" not in request_params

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
