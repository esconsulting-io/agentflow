"""Native extended thinking for Bedrock Claude 3.7+/4.x models.

The model registry declares ``supported_reasoning_efforts`` for the
extended-thinking-capable Bedrock Claude specs, so ``create_chat_completion``
sends ``reasoning_effort`` and LiteLLM translates it into Anthropic's native
``thinking`` parameter. Anthropic enforces two request constraints when
thinking is enabled — sampling overrides (``temperature``/``top_p``) are
rejected, and ``budget_tokens`` must be >= 1024 and < ``max_tokens`` — and
LiteLLM forwards both verbatim, so the service must drop the sampling params
and clamp the effort to the largest declared budget that fits under the
response cap (running without thinking only when even the smallest budget
cannot fit).

Only ``litellm.acompletion`` is mocked; param assembly, the registry mapping,
and the stream wrapper are exercised for real.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from litellm.llms.anthropic.chat.transformation import AnthropicConfig
import pytest

from framework.llm.litellm_service import fold_thinking_delta
from framework.llm.model_registry import get_model_spec

pytestmark = [
    pytest.mark.core,
    pytest.mark.unit,
]

BEDROCK_CLAUDE_4 = "bedrock/anthropic.claude-sonnet-4-20250514-v1:0"
BEDROCK_CLAUDE_3_7 = "bedrock/anthropic.claude-3-7-sonnet-20250219-v1:0"
BEDROCK_CLAUDE_3_5_SONNET = "bedrock/anthropic.claude-3-5-sonnet-20241022-v2:0"
BEDROCK_CLAUDE_3_5_HAIKU = "bedrock/anthropic.claude-3-5-haiku-20241022-v1:0"

THINKING_MODELS = [BEDROCK_CLAUDE_4, BEDROCK_CLAUDE_3_7]
NON_THINKING_MODELS = [BEDROCK_CLAUDE_3_5_SONNET, BEDROCK_CLAUDE_3_5_HAIKU]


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
        svc.enable_overhead_monitoring = False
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
        patch("framework.llm.litellm_service._record_llm_usage_event", new_callable=AsyncMock),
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
@pytest.mark.parametrize("model", THINKING_MODELS)
@pytest.mark.parametrize("effort", ["low", "medium", "high"])
async def test_thinking_effort_sent_and_sampling_params_dropped(service, model, effort):
    params = await _complete_and_capture_params(
        service,
        model=model,
        temperature=0.7,
        top_p=0.9,
        max_tokens=8192,
        reasoning_effort=effort,
    )
    assert params["reasoning_effort"] == effort
    # Anthropic rejects sampling overrides alongside extended thinking.
    assert "temperature" not in params
    assert "top_p" not in params


@pytest.mark.asyncio
@pytest.mark.parametrize("model", THINKING_MODELS)
async def test_none_effort_disables_thinking_and_keeps_temperature(service, model):
    params = await _complete_and_capture_params(
        service,
        model=model,
        temperature=0.7,
        reasoning_effort="none",
    )
    # "none" maps to no Anthropic thinking config, so sampling params survive.
    assert params["reasoning_effort"] == "none"
    assert params["temperature"] == 0.7


@pytest.mark.asyncio
async def test_default_chat_reasoning_effort_enables_thinking(service):
    from config.settings import DEFAULT_CHAT_REASONING_EFFORT

    assert DEFAULT_CHAT_REASONING_EFFORT == "low"
    params = await _complete_and_capture_params(
        service,
        model=BEDROCK_CLAUDE_4,
        temperature=0.7,
        max_tokens=8192,
        reasoning_effort=None,
    )
    assert params["reasoning_effort"] == DEFAULT_CHAT_REASONING_EFFORT
    assert "temperature" not in params


@pytest.mark.asyncio
@pytest.mark.parametrize("model", NON_THINKING_MODELS)
async def test_claude_3_5_bedrock_specs_unchanged(service, model):
    spec = get_model_spec(model)
    assert spec is not None
    assert spec.supported_reasoning_efforts is None

    params = await _complete_and_capture_params(
        service,
        model=model,
        temperature=0.7,
        reasoning_effort="low",
    )
    # No extended-thinking support: reasoning_effort must never be sent and
    # the temperature stays in the request.
    assert "reasoning_effort" not in params
    assert params["temperature"] == 0.7


@pytest.mark.asyncio
@pytest.mark.parametrize("model", THINKING_MODELS)
async def test_unsupported_effort_raises_value_error(service, model):
    with pytest.raises(ValueError, match="not supported by model"):
        await service.create_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            model=model,
            temperature=0.7,
            stream=False,
            reasoning_effort="bogus",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("effort", ["xhigh", "max"])
async def test_claude_3_7_rejects_efforts_over_its_output_cap(service, effort):
    # LiteLLM caps the Bedrock 3.7 Sonnet route at 8192 output tokens, so
    # the "xhigh" (8192) and "max" (16384) budgets cannot fit and the spec
    # does not declare them.
    with pytest.raises(ValueError, match="not supported by model"):
        await service.create_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            model=BEDROCK_CLAUDE_3_7,
            temperature=0.7,
            stream=False,
            reasoning_effort=effort,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(("effort", "budget"), [("xhigh", 8192), ("max", 16384)])
async def test_xhigh_and_max_efforts_send_thinking(service, effort, budget):
    thinking = AnthropicConfig._map_reasoning_effort(reasoning_effort=effort, model=BEDROCK_CLAUDE_4)
    assert thinking == {"type": "enabled", "budget_tokens": budget}

    spec = get_model_spec(BEDROCK_CLAUDE_4)
    assert spec is not None and spec.max_tokens is not None
    params = await _complete_and_capture_params(
        service,
        model=BEDROCK_CLAUDE_4,
        temperature=0.7,
        top_p=0.9,
        max_tokens=spec.max_tokens,
        reasoning_effort=effort,
    )
    assert params["reasoning_effort"] == effort
    assert "temperature" not in params
    assert "top_p" not in params


@pytest.mark.asyncio
async def test_unfit_effort_clamps_to_largest_fitting_budget(service):
    # budget_tokens must be strictly < max_tokens; max's 16384 budget does
    # not fit an 8192-token response cap. Saturating clamp: degrade to
    # "high" (4096), the largest declared effort whose budget fits, keep
    # thinking on, and drop the sampling params.
    with patch("framework.llm.litellm_service.logger") as mock_logger:
        params = await _complete_and_capture_params(
            service,
            model=BEDROCK_CLAUDE_4,
            temperature=0.7,
            max_tokens=8192,
            reasoning_effort="max",
        )
    assert params["reasoning_effort"] == "high"
    assert "temperature" not in params
    assert params["max_tokens"] == 8192
    warning = next(
        call.args[0] for call in mock_logger.warning.call_args_list if "Clamping reasoning_effort" in call.args[0]
    )
    assert "'max'" in warning
    assert "'high'" in warning
    assert "budget_tokens=4096" in warning


@pytest.mark.asyncio
async def test_small_max_tokens_skips_thinking_with_warning(service):
    with patch("framework.llm.litellm_service.logger") as mock_logger:
        params = await _complete_and_capture_params(
            service,
            model=BEDROCK_CLAUDE_4,
            temperature=0.7,
            max_tokens=100,
            reasoning_effort="low",
        )
    # budget_tokens must be < max_tokens; a 100-token cap cannot fit even
    # the smallest declared budget ("low" = 1024), so the request runs
    # without thinking, keeps its sampling params, and warns.
    assert "reasoning_effort" not in params
    assert params["temperature"] == 0.7
    assert params["max_tokens"] == 100
    warning = next(
        call.args[0] for call in mock_logger.warning.call_args_list if "Skipping reasoning_effort" in call.args[0]
    )
    assert "'low'" in warning
    assert "max_tokens=100" in warning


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
        patch("framework.llm.litellm_service._record_llm_usage_event", new_callable=AsyncMock),
        patch("framework.llm.litellm_service._emit_llm_histograms_async"),
        patch("framework.observability.tracing.start_span"),
        patch("framework.observability.metrics.MetricsClient.get"),
    ):
        mock_litellm.acompletion = AsyncMock(return_value=_fake_stream())
        stream = await service.create_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            model=BEDROCK_CLAUDE_4,
            temperature=0.7,
            max_tokens=8192,
            stream=True,
            reasoning_effort="low",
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
