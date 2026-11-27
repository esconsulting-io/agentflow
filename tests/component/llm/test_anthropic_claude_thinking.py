"""Native thinking for direct Anthropic Claude models.

The model registry declares ``reasoning`` for every
thinking-capable ``anthropic/`` Claude spec. Two mechanisms exist:

- ``thinking_mechanism="budget"`` (Claude 4.0–4.5): LiteLLM maps the effort
  to ``{"type": "enabled", "budget_tokens": N}``; the service must fit the
  budget under ``max_tokens`` and reject an unfit request, then drop the sampling
  params LiteLLM forwards verbatim.
- ``thinking_mechanism="adaptive"`` (Claude 4.6+): the service sends native
  ``{"type": "adaptive"}`` plus ``output_config {"effort": ...}`` with no
  ``budget_tokens``, so the clamp never engages; the service still drops the
  sampling params. The registry validates supported efforts independently
  of LiteLLM's model-name recognition.

Claude Opus 4.7+ additionally removed the configurable sampling parameters
from the API, so the registry declares an empty supported-parameter set and
the service omits them even when thinking is off.

Provider and accounting collaborators are doubled. Native request checks also
exercise the pinned SDK's registration, validation and request encoder.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import litellm
from litellm.llms.anthropic.chat.transformation import AnthropicConfig
from litellm.utils import get_optional_params
import pytest

from framework.agents.conversation_memory import MemoryConfig
from framework.llm.model_registry import (
    get_model_spec,
    get_supported_model_ids,
)
from framework.llm.reasoning import REASONING_BUDGET_TOKENS, ReasoningConfig

pytestmark = [
    pytest.mark.core,
    pytest.mark.unit,
]

ANTHROPIC_THINKING_MODELS = [
    "anthropic/claude-opus-4-5-20251101",
    "anthropic/claude-sonnet-4-5-20250929",
    "anthropic/claude-haiku-4-5-20251001",
]

ANTHROPIC_CURRENT_ADAPTIVE_MODELS = [
    "anthropic/claude-fable-5-1",
    "anthropic/claude-fable-5-2",
    "anthropic/claude-opus-5-5",
    "anthropic/claude-sonnet-5-5",
    "anthropic/claude-haiku-5-5",
]

ANTHROPIC_ADAPTIVE_MODELS = [
    "anthropic/claude-opus-4-6",
    "anthropic/claude-sonnet-4-6",
    "anthropic/claude-opus-4-7",
    "anthropic/claude-opus-4-8",
    "anthropic/claude-sonnet-5",
    "anthropic/claude-opus-5",
    "anthropic/claude-fable-5",
    "anthropic/claude-mythos-5",
    *ANTHROPIC_CURRENT_ADAPTIVE_MODELS,
]

# Opus 4.7+ accepts effort="xhigh" and rejects sampling params API-wide.
ANTHROPIC_ADAPTIVE_XHIGH_MODELS = [
    "anthropic/claude-opus-4-7",
    "anthropic/claude-opus-4-8",
    "anthropic/claude-opus-5",
    "anthropic/claude-fable-5",
    "anthropic/claude-mythos-5",
    *ANTHROPIC_CURRENT_ADAPTIVE_MODELS,
]
ANTHROPIC_NO_SAMPLING_MODELS = [
    *ANTHROPIC_ADAPTIVE_XHIGH_MODELS,
    "anthropic/claude-sonnet-5",
    "openrouter/anthropic/claude-opus-4.8",
]
ANTHROPIC_OPTIONAL_THINKING_NO_SAMPLING_MODELS = [
    "anthropic/claude-opus-4-7",
    "anthropic/claude-opus-4-8",
    "anthropic/claude-haiku-5-5",
]
ANTHROPIC_ADAPTIVE_4_6_MODELS = [
    "anthropic/claude-opus-4-6",
    "anthropic/claude-sonnet-4-6",
]


@pytest.fixture()
def service(monkeypatch):
    """Create a LiteLLMService with litellm global config writes suppressed."""
    costs = dict(litellm.model_cost)
    for model in ANTHROPIC_ADAPTIVE_MODELS:
        for key in (model, model.split("/", 1)[1]):
            if key in costs:
                costs[key] = dict(costs[key])
    monkeypatch.setattr(litellm, "model_cost", costs)
    monkeypatch.setattr(litellm, "anthropic_models", set(litellm.anthropic_models))
    with patch("framework.llm.litellm_service.litellm"):
        from framework.llm.litellm_service import LiteLLMService

        svc = LiteLLMService.__new__(LiteLLMService)
        svc.default_model = "openai/gpt-5.4"
        svc.request_timeout = 60
        svc.enable_token_counting = True
        svc.enable_cost_tracking = True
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
        mock_litellm.register_model.side_effect = litellm.register_model
        await service.create_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            model=model,
            stream=False,
            **kwargs,
        )
        return mock_litellm.acompletion.call_args.kwargs


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model,effort",
    [
        ("anthropic/claude-sonnet-5", "low"),
        ("anthropic/claude-mythos-5", "xhigh"),
        ("anthropic/claude-sonnet-4-6", "none"),
    ],
)
async def test_native_adaptive_controls_reach_pinned_sdk_request_without_repricing(service, model, effort):
    bare_model = model.split("/", 1)[1]
    before_prices = {key: value for key, value in litellm.model_cost.get(model, {}).items() if "cost" in key}
    params = await _complete_and_capture_params(
        service, model=model, reasoning=ReasoningConfig.from_effort(effort), max_tokens=8192, temperature=0.7
    )
    optional = get_optional_params(
        model=bare_model,
        custom_llm_provider="anthropic",
        max_tokens=params["max_tokens"],
        thinking=params["thinking"],
        **({"output_config": params["output_config"]} if "output_config" in params else {}),
    )
    body = AnthropicConfig().transform_request(
        model=bare_model,
        messages=params["messages"],
        optional_params=optional,
        litellm_params={},
        headers={},
    )
    assert body["thinking"] == {"type": "disabled" if effort == "none" else "adaptive"}
    if effort != "none":
        assert body["output_config"] == {"effort": effort}
    assert body["max_tokens"] == 8192
    assert {key: value for key, value in litellm.model_cost.get(model, {}).items() if "cost" in key} == before_prices


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ANTHROPIC_THINKING_MODELS)
@pytest.mark.parametrize("effort", ["low", "medium", "high"])
async def test_thinking_effort_sent_and_sampling_params_dropped(service, model, effort):
    params = await _complete_and_capture_params(
        service,
        model=model,
        temperature=0.7,
        top_p=0.9,
        max_tokens=8192,
        reasoning=ReasoningConfig.from_effort(effort),
    )
    assert params["reasoning_effort"] == effort
    # Anthropic rejects sampling overrides alongside extended thinking.
    assert "temperature" not in params
    assert "top_p" not in params


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ANTHROPIC_THINKING_MODELS)
async def test_none_effort_disables_thinking_and_keeps_temperature(service, model):
    params = await _complete_and_capture_params(
        service,
        model=model,
        temperature=0.7,
        reasoning=ReasoningConfig.from_effort("none"),
    )
    # "none" maps to no Anthropic thinking config, so sampling params survive.
    assert params["reasoning_effort"] == "none"
    assert params["temperature"] == 0.7


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ANTHROPIC_ADAPTIVE_MODELS)
@pytest.mark.parametrize("effort", ["low", "medium", "high", "max"])
async def test_adaptive_effort_sent_and_sampling_params_dropped(service, model, effort):
    params = await _complete_and_capture_params(
        service,
        model=model,
        temperature=0.7,
        top_p=0.9,
        max_tokens=8192,
        reasoning=ReasoningConfig.from_effort(effort),
    )
    assert params["thinking"] == {"type": "adaptive"}
    assert params["output_config"]["effort"] == effort
    # Anthropic rejects sampling overrides alongside thinking.
    assert "temperature" not in params
    assert "top_p" not in params


@pytest.mark.asyncio
@pytest.mark.parametrize("show_reasoning", [True, False])
async def test_show_reasoning_sets_adaptive_thinking_display(service, show_reasoning):
    params = await _complete_and_capture_params(
        service,
        model="anthropic/claude-opus-4-8",
        temperature=0.7,
        max_tokens=8192,
        reasoning=ReasoningConfig.from_effort("high"),
        show_reasoning=show_reasoning,
    )

    assert params["thinking"] == {"type": "adaptive", "display": "summarized" if show_reasoning else "omitted"}
    assert params["output_config"]["effort"] == "high"


@pytest.mark.asyncio
@pytest.mark.parametrize("show_reasoning", [True, False])
async def test_show_reasoning_sends_budget_thinking_natively_with_display(service, show_reasoning):
    params = await _complete_and_capture_params(
        service,
        model="anthropic/claude-sonnet-4-5-20250929",
        temperature=0.7,
        max_tokens=8192,
        reasoning=ReasoningConfig.from_effort("high"),
        show_reasoning=show_reasoning,
    )

    assert params["thinking"]["type"] == "enabled"
    assert params["thinking"]["budget_tokens"] >= 1024
    assert params["thinking"]["display"] == ("summarized" if show_reasoning else "omitted")
    assert "reasoning_effort" not in params


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["anthropic/claude-sonnet-4-6", "anthropic/claude-opus-4-8"])
async def test_show_reasoning_does_not_enable_disabled_anthropic_thinking(service, model):
    params = await _complete_and_capture_params(
        service,
        model=model,
        temperature=0.7,
        reasoning=ReasoningConfig.from_effort("none"),
        show_reasoning=True,
    )

    assert params.get("thinking") in (None, {"type": "disabled"})
    assert "display" not in (params.get("thinking") or {})


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ANTHROPIC_ADAPTIVE_XHIGH_MODELS)
async def test_adaptive_xhigh_sent_on_opus_4_7_plus(service, model):
    params = await _complete_and_capture_params(
        service,
        model=model,
        temperature=0.7,
        top_p=0.9,
        max_tokens=8192,
        reasoning=ReasoningConfig.from_effort("xhigh"),
    )
    assert params["thinking"] == {"type": "adaptive"}
    assert params["output_config"]["effort"] == "xhigh"
    assert "temperature" not in params
    assert "top_p" not in params


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ANTHROPIC_ADAPTIVE_4_6_MODELS)
async def test_adaptive_xhigh_rejected_on_4_6_generation(service, model):
    # LiteLLM rejects output_config effort="xhigh" for the 4.6 generation at
    # request-build time, so the specs must not declare it and the registry
    # mapping must fail loudly instead of letting the provider 400.
    assert AnthropicConfig._validate_effort_for_model(model, "xhigh", custom_llm_provider="anthropic") is not None

    with pytest.raises(ValueError, match="not supported by model"):
        await service.create_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            model=model,
            temperature=0.7,
            stream=False,
            reasoning=ReasoningConfig.from_effort("xhigh"),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ANTHROPIC_ADAPTIVE_4_6_MODELS)
async def test_adaptive_none_effort_disables_thinking_and_keeps_temperature(service, model):
    # "none" maps to no Anthropic thinking config, so sampling params survive
    # on the 4.6 generation (which still accepts them without thinking).
    assert (
        AnthropicConfig._map_reasoning_effort(reasoning_effort="none", model=model, custom_llm_provider="anthropic")
        is None
    )

    params = await _complete_and_capture_params(
        service,
        model=model,
        temperature=0.7,
        reasoning=ReasoningConfig.from_effort("none"),
    )
    assert params["thinking"] == {"type": "disabled"}
    assert params["temperature"] == 0.7


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ANTHROPIC_OPTIONAL_THINKING_NO_SAMPLING_MODELS)
async def test_opus_4_7_plus_never_sends_sampling_params(service, model):
    # Opus 4.7+ removed sampling parameters from the API entirely — even with
    # thinking off ("none"), temperature/top_p must be omitted.
    spec = get_model_spec(model)
    assert spec is not None
    assert spec.supported_sampling_params == frozenset()

    params = await _complete_and_capture_params(
        service,
        model=model,
        temperature=0.7,
        top_p=0.9,
        reasoning=ReasoningConfig.from_effort("none"),
    )
    assert params["thinking"] == {"type": "disabled"}
    assert "temperature" not in params
    assert "top_p" not in params


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ANTHROPIC_ADAPTIVE_MODELS)
async def test_adaptive_efforts_never_budget_clamp(service, model):
    # Adaptive thinking has no budget_tokens, so the budget-fit clamp must
    # no-op: even a tiny max_tokens keeps the requested effort, with no
    # clamp/skip warning.
    with patch("framework.llm.litellm_service.logger") as mock_logger:
        params = await _complete_and_capture_params(
            service,
            model=model,
            temperature=0.7,
            max_tokens=100,
            reasoning=ReasoningConfig.from_effort("max"),
        )
        assert params["thinking"] == {"type": "adaptive"}
        assert params["output_config"]["effort"] == "max"
        assert params["max_tokens"] == 100
        assert "temperature" not in params
        assert not any(
            "Clamping reasoning_effort" in call.args[0] or "Skipping reasoning_effort" in call.args[0]
            for call in mock_logger.warning.call_args_list
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ANTHROPIC_THINKING_MODELS + ANTHROPIC_ADAPTIVE_MODELS)
async def test_unsupported_effort_raises_value_error(service, model):
    with pytest.raises(ValueError, match="reasoning effort must be one of"):
        await service.create_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            model=model,
            temperature=0.7,
            stream=False,
            reasoning=ReasoningConfig.from_effort("bogus"),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(("effort", "budget"), [("xhigh", 8192), ("max", 16384)])
async def test_xhigh_and_max_efforts_send_thinking(service, effort, budget):
    model = "anthropic/claude-sonnet-4-5-20250929"
    thinking = AnthropicConfig._map_reasoning_effort(
        reasoning_effort=effort, model=model, custom_llm_provider="anthropic"
    )
    assert thinking == {"type": "enabled", "budget_tokens": budget}

    spec = get_model_spec(model)
    assert spec is not None and spec.max_tokens is not None
    # No max_tokens: the catalog maximum is sent and the thinking budget fits under it.
    params = await _complete_and_capture_params(
        service,
        model=model,
        temperature=0.7,
        top_p=0.9,
        reasoning=ReasoningConfig.from_effort(effort),
    )
    assert params["max_tokens"] == spec.max_tokens
    assert params["reasoning_effort"] == effort
    assert "temperature" not in params
    assert "top_p" not in params


@pytest.mark.asyncio
@pytest.mark.parametrize("effort", ["xhigh", "max"])
async def test_unfit_effort_is_rejected_instead_of_clamped(service, effort):
    # The resolver preserves the caller's effort; the provider adapter rejects
    # an Anthropic budget that cannot fit under max_tokens.
    with pytest.raises(ValueError, match="must exceed reasoning budget"):
        await _complete_and_capture_params(
            service,
            model="anthropic/claude-sonnet-4-5-20250929",
            temperature=0.7,
            max_tokens=8192,
            reasoning=ReasoningConfig.from_effort(effort),
        )


@pytest.mark.asyncio
async def test_small_max_tokens_rejects_reasoning_instead_of_skipping(service):
    with pytest.raises(ValueError, match="must exceed reasoning budget"):
        await _complete_and_capture_params(
            service,
            model="anthropic/claude-opus-4-5-20251101",
            temperature=0.7,
            max_tokens=100,
            reasoning=ReasoningConfig.from_effort("low"),
        )


@pytest.mark.asyncio
async def test_default_effort_small_cap_runs_without_thinking(service):
    # Background callers that rely on the default effort with a small
    # response cap keep working: no thinking config, sampling params intact.
    params = await _complete_and_capture_params(
        service,
        model="anthropic/claude-opus-4-5-20251101",
        temperature=0.7,
        max_tokens=100,
        reasoning=ReasoningConfig.from_effort(None),
    )
    assert "reasoning_effort" not in params
    assert params["temperature"] == 0.7
    assert params["max_tokens"] == 100


@pytest.mark.asyncio
async def test_omitted_reasoning_effort_stays_omitted(service):
    params = await _complete_and_capture_params(
        service,
        model="anthropic/claude-sonnet-4-5-20250929",
        temperature=0.7,
        max_tokens=8192,
        reasoning=ReasoningConfig.from_effort(None),
    )
    assert "reasoning_effort" not in params
    assert params["temperature"] == 0.7


BEDROCK_THINKING_MODELS = [
    "bedrock/anthropic.claude-sonnet-4-20250514-v1:0",
    "bedrock/anthropic.claude-3-7-sonnet-20250219-v1:0",
]


def _anthropic_family_specs_with_mechanism(mechanism: str) -> list[str]:
    return [
        model_id
        for model_id in get_supported_model_ids()
        for spec in [get_model_spec(model_id)]
        if spec is not None and spec.thinking_mechanism == mechanism
    ]


def test_anthropic_family_thinking_spec_coverage():
    """Locks exactly which anthropic-family specs declare reasoning efforts."""
    declaring = [
        model_id
        for model_id in get_supported_model_ids()
        for spec in [get_model_spec(model_id)]
        if spec is not None
        and spec.provider in ("anthropic", "bedrock")
        and spec.reasoning.state in {"supported", "mandatory"}
    ]
    assert sorted(declaring) == sorted(ANTHROPIC_THINKING_MODELS + ANTHROPIC_ADAPTIVE_MODELS + BEDROCK_THINKING_MODELS)


def test_default_output_limit_fits_every_budget_thinking_effort():
    """An agent turn with no max_tokens never sends a thinking budget the provider rejects.

    Budget thinking requires ``budget_tokens < max_tokens``; the default limit is
    the catalog maximum fitted to the context window, so it must exceed the
    budget of every effort the model declares.
    """
    config = MemoryConfig()
    unfit = {
        model_id: (effort, config.output_token_limit_for(model_id, None))
        for model_id in _anthropic_family_specs_with_mechanism("budget")
        for effort in get_model_spec(model_id).reasoning.supported_efforts
        if effort in REASONING_BUDGET_TOKENS
        and config.output_token_limit_for(model_id, None) <= REASONING_BUDGET_TOKENS[effort]
    }
    assert unfit == {}


def test_thinking_mechanism_matches_declared_efforts():
    """The chat path gates Anthropic thinking on spec.thinking_mechanism.

    Registry-wide: every anthropic-family spec that declares reasoning
    efforts sets a mechanism — "budget" on the budget-mapped 4.0–4.5 specs,
    "adaptive" on the 4.6+ specs — and no other spec sets one. A spec that
    declared efforts without a mechanism would forward sampling params
    alongside thinking and get rejected by Anthropic.
    """
    assert sorted(_anthropic_family_specs_with_mechanism("budget")) == sorted(
        ANTHROPIC_THINKING_MODELS + BEDROCK_THINKING_MODELS
    )
    assert sorted(_anthropic_family_specs_with_mechanism("adaptive")) == sorted(ANTHROPIC_ADAPTIVE_MODELS)

    mechanism_less_declaring = [
        model_id
        for model_id in get_supported_model_ids()
        for spec in [get_model_spec(model_id)]
        if spec is not None
        and spec.provider in ("anthropic", "bedrock")
        and spec.reasoning.state in {"supported", "mandatory"}
        and spec.thinking_mechanism is None
    ]
    assert mechanism_less_declaring == []


def test_anthropic_sampling_capabilities_match_reviewed_models():
    """Locks the empty sampling capability set for Anthropic routes."""
    no_sampling = [
        model_id
        for model_id in get_supported_model_ids()
        for spec in [get_model_spec(model_id)]
        if spec is not None
        and (spec.provider == "anthropic" or model_id.startswith("openrouter/anthropic/"))
        and not spec.supported_sampling_params
    ]
    assert sorted(no_sampling) == sorted(ANTHROPIC_NO_SAMPLING_MODELS)


@pytest.mark.parametrize("model", _anthropic_family_specs_with_mechanism("budget"))
def test_every_supported_effort_budget_fits_under_spec_max_tokens(model):
    """Anthropic requires budget_tokens >= 1024 and < max_tokens.

    Locks every budget-mechanism spec's declared efforts against the
    installed LiteLLM effort -> budget_tokens mapping at the spec's
    advertised output cap.
    """
    spec = get_model_spec(model)
    assert spec is not None
    assert spec.max_tokens is not None
    assert spec.reasoning.supported_efforts

    for effort in spec.reasoning.supported_efforts:
        thinking = AnthropicConfig._map_reasoning_effort(
            reasoning_effort=effort,
            model=model,
            custom_llm_provider=spec.provider,
        )
        if effort == "none":
            assert thinking is None
            continue
        assert thinking is not None
        assert thinking["type"] == "enabled"
        assert 1024 <= thinking["budget_tokens"] < spec.max_tokens


@pytest.mark.asyncio
@pytest.mark.parametrize("model", _anthropic_family_specs_with_mechanism("adaptive"))
async def test_every_adaptive_effort_builds_native_request(service, model):
    """Every reviewed adaptive effort reaches the native provider contract."""
    spec = get_model_spec(model)
    assert spec is not None
    assert spec.reasoning.supported_efforts

    for effort in spec.reasoning.supported_efforts:
        params = await _complete_and_capture_params(
            service,
            model=model,
            temperature=0.7,
            reasoning=ReasoningConfig.from_effort(effort),
        )
        if effort == "none":
            assert params["thinking"] == {"type": "disabled"}
            continue
        assert params["thinking"] == {"type": "adaptive"}
        assert params["output_config"]["effort"] == effort
