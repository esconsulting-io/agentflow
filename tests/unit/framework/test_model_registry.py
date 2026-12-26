from __future__ import annotations

from dataclasses import asdict, fields, is_dataclass, replace
from datetime import date
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ValidationError
import pytest

from agentflow_core.llm.llm_config import (
    LLMGenerationConfig,
    apply_llm_config_update,
    build_llm_config,
    validate_llm_config_update,
)
import agentflow_core.llm.model_registry as model_registry
from agentflow_core.llm.model_registry import (
    NO_REASONING_CONTROLS,
    REASONING_EFFORT_ORDER,
    REASONING_EFFORT_VALUES,
    ModelSpec,
    RateTable,
    ReasoningCapabilities,
    SupportedModelId,
    get_canonical_model_id,
    get_model_catalog_ids,
    get_model_provider,
    get_model_spec,
    get_supported_embedding_model_ids,
    get_supported_model_ids,
    is_supported_model,
    map_text_verbosity_for_model,
    normalize_supported_model_id,
    sampling_constraints_payload,
    sort_model_ids_for_display,
    supports_json_schema_response_format,
    supports_tools,
    supports_top_p,
    validate_model_specs,
)
from agentflow_core.llm.reasoning import (
    ReasoningConfig,
    ReasoningNotSupportedError,
    encode_openrouter_reasoning,
    encode_openrouter_reasoning_visibility,
    request_reasoning_efforts,
    resolve_reasoning,
)
from agentflow_core.model_requests.response_formats import strict_json_schema


def _rates(**rates: str | None) -> dict[str, Decimal | None]:
    """Build an expected rate table; ``None`` states an unpublished bucket."""
    return {name: None if value is None else Decimal(value) for name, value in rates.items()}


def _flat_effort(spec: ModelSpec | None, effort: str) -> str | None:
    """The effort one flat effort value resolves to for one model.

    ``"none"`` resolves to a disabled decision that carries no effort, which is
    why these assertions expect ``None`` rather than the literal string.
    """
    return resolve_reasoning(ReasoningConfig.from_effort(effort), spec).effective_effort


def test_default_reasoning_effort_stays_latency_conservative() -> None:
    assert model_registry.DEFAULT_REASONING_EFFORT == "low"
    assert supports_top_p("openai/model-not-in-registry") is False


def test_sampling_constraints_publish_safe_model_specific_defaults() -> None:
    restricted = ModelSpec(
        name="Restricted Top P",
        context_window=128000,
        provider="test",
        supported_sampling_params=frozenset({"top_p"}),
        top_p_min=0.99,
        top_p_max=1.0,
        top_p_max_inclusive=False,
        released_at="2026-09-01",
    )
    normal = get_model_spec("gemini/gemini-3.1-pro-preview")

    assert normal is not None
    assert sampling_constraints_payload(restricted)["top_p"] == {
        "minimum": "0.99",
        "maximum": "1",
        "minimum_inclusive": True,
        "maximum_inclusive": False,
        "default": "0.99",
    }
    assert sampling_constraints_payload(normal)["top_p"]["default"] == "1"


def test_reasoning_resolver_preserves_explicit_intent_and_fails_closed() -> None:
    spec = ModelSpec(
        name="OpenRouter reasoning model",
        context_window=128000,
        provider="openrouter",
        reasoning=ReasoningCapabilities(
            state="supported",
            effort_support="allowlist",
            supported_efforts=("low", "high"),
            supports_max_tokens=True,
            default_effort="low",
            supports_enabled=True,
            supports_disabled=True,
        ),
        released_at="2026-08-23",
    )

    effort = resolve_reasoning(ReasoningConfig(mode="effort", effort="high"), spec)
    assert effort.effective_effort == "high"
    assert effort.config.mode == "effort"
    assert encode_openrouter_reasoning(effort, spec) == {"effort": "high"}
    assert encode_openrouter_reasoning(resolve_reasoning(ReasoningConfig(mode="enabled"), spec), spec) == {
        "effort": "low"
    }
    assert encode_openrouter_reasoning(resolve_reasoning(ReasoningConfig(mode="disabled"), spec), spec) == {
        "enabled": False
    }
    assert encode_openrouter_reasoning(
        resolve_reasoning(ReasoningConfig(mode="budget", reasoning_budget_tokens=4096), spec), spec
    ) == {"max_tokens": 4096}

    with pytest.raises(ValueError, match="reasoning effort 'medium' is not supported"):
        resolve_reasoning(ReasoningConfig(mode="effort", effort="medium"), spec)


def test_openrouter_reasoning_visibility_is_separate_from_reasoning_config() -> None:
    spec = ModelSpec(
        name="OpenRouter visibility test model",
        context_window=128000,
        provider="openrouter",
        reasoning=ReasoningCapabilities(
            state="supported",
            effort_support="none",
            supports_max_tokens=False,
            supports_enabled=True,
            supports_disabled=True,
        ),
        released_at="2026-08-23",
    )

    assert encode_openrouter_reasoning_visibility(None, spec) == {}
    assert encode_openrouter_reasoning_visibility(True, spec) == {"exclude": False}
    assert encode_openrouter_reasoning_visibility(False, spec) == {"exclude": True}

    with pytest.raises(ValidationError):
        ReasoningConfig(mode="enabled", exclude=True)  # type: ignore[call-arg]

    with pytest.raises(ValueError, match="non-OpenRouter"):
        encode_openrouter_reasoning_visibility(False, get_model_spec("openai/gpt-5.4-mini"))


def test_reasoning_enable_and_disable_follow_provider_capabilities() -> None:
    direct_model = get_model_spec("openai/gpt-5.4-mini")
    assert direct_model is not None
    enabled = resolve_reasoning(ReasoningConfig(mode="enabled"), direct_model)
    assert enabled.effective_effort == "low"

    unsupported_model = get_model_spec("openrouter/meta-llama/llama-3.3-70b-instruct")
    assert unsupported_model is not None
    disabled = resolve_reasoning(ReasoningConfig(mode="disabled"), unsupported_model)
    assert disabled.reason == "disabled_unsupported"
    # A legacy "none" against a model with no reasoning controls is accepted and
    # carries no effort to the provider — it must not become a rejection.
    assert disabled.effective_effort is None
    unknown = resolve_reasoning(ReasoningConfig.from_effort("none"), get_model_spec("provider/unknown-model"))
    assert unknown.reason == "disabled_unknown_model"
    assert unknown.effective_effort is None


def test_openrouter_boolean_reasoning_uses_enabled_disabled_without_fake_effort() -> None:
    spec = ModelSpec(
        name="OpenRouter boolean reasoning model",
        context_window=128000,
        provider="openrouter",
        reasoning=ReasoningCapabilities(
            state="supported",
            effort_support="none",
            supports_max_tokens=False,
            supports_enabled=True,
            supports_disabled=True,
        ),
        released_at="2026-08-23",
    )

    enabled = resolve_reasoning(ReasoningConfig(mode="enabled"), spec)
    disabled = resolve_reasoning(ReasoningConfig(mode="disabled"), spec)
    assert enabled.effective_effort is None
    assert encode_openrouter_reasoning(enabled, spec) == {"enabled": True}
    assert encode_openrouter_reasoning(disabled, spec) == {"enabled": False}

    with pytest.raises(ValueError, match="does not expose an effort selector"):
        resolve_reasoning(ReasoningConfig(mode="effort", effort="low"), spec)


def test_effort_controls_require_a_catalog_default_for_every_provider() -> None:
    model_id = "openrouter/openai/gpt-5.4"
    spec = ModelSpec(
        name="OpenRouter catalog reasoning model",
        context_window=128000,
        provider="openrouter",
        reasoning=ReasoningCapabilities(
            state="supported",
            effort_support="all",
            supports_max_tokens=True,
            supports_enabled=True,
            supports_disabled=True,
        ),
        released_at="2026-08-23",
    )

    with pytest.raises(ValueError, match="must resolve a default reasoning effort"):
        validate_model_specs({model_id: spec}, source="OpenRouter route")


def test_reasoning_config_rejects_ambiguous_and_legacy_shapes() -> None:
    with pytest.raises(ValidationError):
        ReasoningConfig(mode="effort", effort="none")
    with pytest.raises(ValidationError):
        LLMGenerationConfig(
            model="openai/gpt-5.4-mini",
            reasoning=ReasoningConfig(mode="effort", effort="low"),
            reasoning_effort="low",
        )
    with pytest.raises(ValueError, match="include_reasoning must be a boolean"):
        build_llm_config({"model": "openai/gpt-5.4-mini", "include_reasoning": "false"})


def test_code_owned_models_have_an_explicit_sampling_capability_state() -> None:
    expected_without_sampling = {
        "openai/gpt-6-astra",
        "openai/gpt-6.1-sol",
        "openai/gpt-6-luna",
        "openai/gpt-6.2-astra",
        "openai/gpt-6.2-sol",
        "openai/gpt-6.1-terra",
        "anthropic/claude-fable-5-1",
        "anthropic/claude-fable-5-2",
        "anthropic/claude-opus-5-5",
        "anthropic/claude-sonnet-5-5",
        "bedrock/anthropic.claude-sonnet-5-5",
        "anthropic/claude-haiku-5-5",
        "gemini/gemini-3.8-flash",
        "gemini/gemini-3.5-flash-lite",
        "anthropic/claude-fable-5",
        "anthropic/claude-mythos-5",
        "anthropic/claude-opus-5",
        "anthropic/claude-opus-4-7",
        "anthropic/claude-opus-4-8",
        "anthropic/claude-sonnet-5",
        "openrouter/anthropic/claude-opus-4.8",
    }
    actual_without_sampling = {
        model_id
        for model_id, spec in model_registry._CANONICAL_REGISTRY.items()
        if model_registry.get_model_category(model_id) == "chat" and not spec.supported_sampling_params
    }

    assert actual_without_sampling == expected_without_sampling

    expected_without_top_p = {
        "openai/gpt-5.6-sol",
        "openai/gpt-5.6-terra",
        "openai/gpt-5.6-luna",
        "openai/gpt-5.5",
        "openai/gpt-5.5-pro",
        "openai/gpt-5.4",
        "openai/gpt-5.4-mini",
    }
    actual_without_top_p = {
        model_id
        for model_id, spec in model_registry._CANONICAL_REGISTRY.items()
        if spec.supported_sampling_params == frozenset({"temperature", "frequency_penalty", "presence_penalty"})
    }

    assert actual_without_top_p == expected_without_top_p
    nano = get_model_spec("openai/gpt-5.4-nano")
    assert nano is not None
    assert nano.supported_sampling_params == frozenset(model_registry.SAMPLING_PARAMETER_NAMES)


def test_model_spec_rejects_unknown_sampling_parameters() -> None:
    with pytest.raises(ValueError, match="Unsupported sampling parameter names"):
        ModelSpec(
            "Untrusted model",
            128_000,
            "openai",
            supported_sampling_params=frozenset({"unknown_parameter"}),
            released_at="2026-08-20",
        )


def test_gpt_55_is_registered_with_current_limits_and_pricing() -> None:
    spec = get_model_spec("openai/gpt-5.5")

    assert spec is not None
    assert spec.name == "GPT-5.5 Thinking"
    assert spec.context_window == 1_050_000
    assert spec.max_tokens == 128_000
    assert spec.cost_per_1k_tokens == _rates(
        input="0.005",
        output="0.03",
        cached="0.0005",
        cache_write=None,
    )
    assert spec.long_context_token_threshold == 272_000
    assert spec.long_context_cost_per_1k_tokens == _rates(
        input="0.01",
        output="0.045",
        cached="0.001",
        cache_write=None,
    )
    assert spec.supported_text_verbosity == ("low", "medium", "high")
    assert spec.supports_top_p is False


def test_gpt_55_current_api_variants_are_registered_with_exact_ids() -> None:
    supported = get_supported_model_ids()

    assert "openai/gpt-5.5" in supported
    assert "openai/gpt-5.5-pro" in supported
    assert "openai/chat-latest" not in supported
    assert "chat-latest" not in supported
    assert "openai/gpt-5.5-instant" not in supported
    assert "openai/gpt-5.5-thinking" not in supported
    assert get_model_spec("openai/chat-latest") is None
    assert get_model_spec("chat-latest") is None
    assert get_canonical_model_id("openai/chat-latest") is None
    assert get_canonical_model_id("chat-latest") is None
    with pytest.raises(ValueError, match="Unsupported model"):
        normalize_supported_model_id("openai/chat-latest")


def test_supported_embedding_models_have_specs_without_polluting_chat_model_ids() -> None:
    embedding_ids = get_supported_embedding_model_ids()

    assert embedding_ids == (
        "openai/text-embedding-3-small",
        "openai/text-embedding-3-large",
        "openai/text-embedding-ada-002",
        "bedrock/amazon.titan-embed-text-v2:0",
        "openrouter/openai/text-embedding-3-small",
    )
    assert set(embedding_ids).isdisjoint(get_supported_model_ids())

    small = get_model_spec("openai/text-embedding-3-small")
    assert small is not None
    routed = get_model_spec("openrouter/openai/text-embedding-3-small")
    assert routed is not None
    assert routed.name == small.name
    assert routed.provider == "openrouter"
    assert small.provider == "openai"
    assert small.cost_per_1k_tokens == _rates(input="0.00002", output="0", cached=None, cache_write=None)


def test_current_claude_5_models_are_registered_but_not_silently_tenant_enabled() -> None:
    expected_rates = {
        "anthropic/claude-sonnet-5": _rates(input="0.002", output="0.01", cached="0.0002", cache_write="0.0025"),
        "anthropic/claude-opus-5": _rates(input="0.005", output="0.025", cached="0.0005", cache_write="0.00625"),
        "anthropic/claude-fable-5": _rates(input="0.01", output="0.05", cached="0.001", cache_write="0.0125"),
        "anthropic/claude-mythos-5": _rates(input="0.01", output="0.05", cached="0.001", cache_write="0.0125"),
    }

    for model_id, rates in expected_rates.items():
        spec = get_model_spec(model_id)
        assert spec is not None
        assert spec.cost_per_1k_tokens == rates
        assert spec.context_window == 1_000_000
        assert spec.max_tokens == 128_000
        assert model_id not in model_registry.get_default_enabled_model_ids()


def test_current_gpt_56_models_use_live_first_party_rates_without_silent_tenant_enablement() -> None:
    expected_rates = {
        "openai/gpt-5.6-sol": (
            _rates(input="0.004", output="0.02", cached="0.0004", cache_write=None),
            _rates(input="0.008", output="0.03", cached="0.0008", cache_write=None),
        ),
        "openai/gpt-5.6-terra": (
            _rates(input="0.002", output="0.012", cached="0.0002", cache_write=None),
            _rates(input="0.004", output="0.018", cached="0.0004", cache_write=None),
        ),
        "openai/gpt-5.6-luna": (
            _rates(input="0.0002", output="0.0012", cached="0.00002", cache_write=None),
            _rates(input="0.0004", output="0.0018", cached="0.00004", cache_write=None),
        ),
    }

    for model_id, (standard, long_context) in expected_rates.items():
        spec = get_model_spec(model_id)
        assert spec is not None
        assert spec.cost_per_1k_tokens == standard
        assert spec.long_context_token_threshold == 272_000
        assert spec.long_context_cost_per_1k_tokens == long_context
        assert model_id not in model_registry.get_default_enabled_model_ids()

    pro = get_model_spec("openai/gpt-5.5-pro")
    assert pro is not None
    assert pro.context_window == 1_050_000
    assert pro.max_tokens == 128_000
    assert pro.cost_per_1k_tokens == _rates(
        input="0.03",
        output="0.18",
        cached=None,
        cache_write=None,
    )
    assert pro.long_context_cost_per_1k_tokens == _rates(
        input="0.06",
        output="0.27",
        cached=None,
        cache_write=None,
    )
    assert pro.supports_top_p is False


def test_gpt_54_mini_aligned_to_litellm_catalog_272k_for_tool_defaults() -> None:
    spec = get_model_spec("openai/gpt-5.4-mini")

    assert spec is not None
    assert "openai/gpt-5.4-mini" == "openai/gpt-5.4-mini"
    assert spec.context_window == 272_000
    assert spec.max_tokens == 128_000
    assert spec.reasoning.supported_efforts == ("none", "low", "medium", "high", "xhigh")


def test_llm_config_mutations_reject_unsupported_top_p_in_existing_and_new_configs() -> None:
    with pytest.raises(ValueError, match="does not support Top P overrides"):
        build_llm_config({"model": "openai/gpt-5.5", "top_p": 0.8})

    with pytest.raises(ValueError, match="does not support Top P overrides"):
        validate_llm_config_update({"model": "openai/gpt-5.5", "top_p": 0.8})

    with pytest.raises(ValueError, match="does not support Top P overrides"):
        apply_llm_config_update({"model": "openai/gpt-5.5"}, {"top_p": 0.8})

    for model in ("openai/gpt-5.4", "openai/gpt-5.4-mini", "openai/gpt-5.5"):
        with pytest.raises(ValueError, match="does not support Top P overrides"):
            apply_llm_config_update(
                {"model": model, "top_p": 0.8},
                {"max_tokens": 2048},
            )

    assert apply_llm_config_update(
        {"model": "openai/gpt-5.4-nano", "top_p": 0.8},
        {"max_tokens": 2048},
    ) == {"model": "openai/gpt-5.4-nano", "top_p": 0.8, "max_tokens": 2048}
    assert apply_llm_config_update(
        {"model": "openai/gpt-5.5", "top_p": 0.8},
        {"top_p": None},
    ) == {"model": "openai/gpt-5.5"}


def test_top_p_value_obeys_effective_model_range(monkeypatch) -> None:
    model_id = "openai/gpt-5.4-nano"
    restricted = replace(get_model_spec(model_id), top_p_min=0.99, top_p_max=1.0, top_p_max_inclusive=False)
    code_lookup = model_registry.get_model_spec
    for module in ("agentflow_core.llm.model_registry", "agentflow_core.llm.llm_config"):
        monkeypatch.setattr(
            f"{module}.get_model_spec", lambda model: restricted if model == model_id else code_lookup(model)
        )

    assert build_llm_config({"model": model_id, "top_p": 0.99})["top_p"] == 0.99
    with pytest.raises(ValueError, match="outside the supported range"):
        build_llm_config({"model": model_id, "top_p": 0.8})
    with pytest.raises(ValueError, match="outside the supported range"):
        LLMGenerationConfig(model=model_id, top_p=1.0)


def test_generation_config_rejects_new_unsupported_top_p() -> None:
    with pytest.raises(ValueError, match="does not support Top P overrides"):
        LLMGenerationConfig(model="openai/gpt-5.5", top_p=0.8)


def test_openai_release_snapshot_aliases_are_lookup_only() -> None:
    canonical = get_model_spec("openai/gpt-5.4-mini")

    assert get_model_spec("gpt-5.4-mini-2026-03-17") is canonical
    assert get_model_spec("openai/gpt-5.4-mini-2026-03-17") is canonical
    assert get_model_spec("gpt-5.4-mini-2026-03-18") is None
    assert get_canonical_model_id("gpt-5.4-mini-2026-03-17") == "openai/gpt-5.4-mini"
    assert get_canonical_model_id("openai/gpt-5.4-mini-2026-03-17") == "openai/gpt-5.4-mini"
    assert get_canonical_model_id("gpt-5.4-mini-2026-03-18") is None

    assert "openai/gpt-5.4-mini-2026-03-17" not in get_supported_model_ids()
    assert is_supported_model("openai/gpt-5.4-mini-2026-03-17") is False
    with pytest.raises(ValueError, match="Unsupported model"):
        normalize_supported_model_id("openai/gpt-5.4-mini-2026-03-17")


def test_default_agent_model_is_supported() -> None:
    assert is_supported_model("openai/gpt-5.4")


def test_static_catalog_is_the_runtime_candidate_registry() -> None:
    assert get_supported_model_ids() == [
        model for model in model_registry._CANONICAL_REGISTRY if model_registry.get_model_category(model) == "chat"
    ]
    assert set(model_registry.get_image_generation_model_ids()).isdisjoint(get_supported_model_ids())
    assert get_model_spec("openai/gpt-5.4") == model_registry._CANONICAL_REGISTRY["openai/gpt-5.4"]


def test_static_catalog_digest_and_pi_provenance_are_verifiable() -> None:
    catalog_path = Path(model_registry.__file__).with_name("catalog") / "models.json"
    payload = json.loads(catalog_path.read_text(encoding="utf-8"))
    normalized_models = json.dumps(payload["models"], sort_keys=True, separators=(",", ":")).encode()

    assert "content_sha256" not in payload
    assert model_registry.get_code_catalog_digest() == sha256(normalized_models).hexdigest()
    assert payload["source"]["git_revision"] == "781152fc24841dc54b22284514604048ebe5e2c9"
    assert payload["source"]["package_sha256"] == "511a16f004f6431d79ea4c153fa0ea5d1b56e852c2b52f0fb5dbcb9a53aab7bc"
    assert payload["source"]["license"] == "MIT"
    license_bytes = catalog_path.with_name(payload["source"]["attribution_file"]).read_bytes()
    assert sha256(license_bytes).hexdigest() == payload["source"]["license_sha256"]
    assert license_bytes.startswith(b"MIT License")


# OpenRouter's GET /api/v1/models as published on 2026-09-27 (reasoning metadata and per-token pricing).
_OPENROUTER_FIXTURE = Path(__file__).parents[2] / "fixtures" / "openrouter_catalog_models_20260927.json"
_OPENROUTER_RESTORED_FIXTURE = Path(__file__).parents[2] / "fixtures" / "openrouter_catalog_models_20261128.json"
# OpenRouter publishes exact per-token decimals and the catalog stores their exact x1000 shift; the slack only
# absorbs a non-terminating price (e.g. Gemini 3.5 Flash cache writes, $1/12 per million tokens) written shorter.
_OPENROUTER_PRICE_TOLERANCE = Decimal("0.001")
_OPENROUTER_PRICE_KEYS = {
    "input": "prompt",
    "output": "completion",
    "cached": "input_cache_read",
    "cache_write": "input_cache_write",
}


def _published_openrouter_reasoning(entry: dict[str, Any]) -> ReasoningCapabilities:
    """Parse one OpenRouter model's published reasoning metadata as an independent oracle."""
    if "reasoning" not in entry:
        return ReasoningCapabilities(state="unknown")

    raw_reasoning = entry["reasoning"]
    if raw_reasoning is None:
        return ReasoningCapabilities(state="unsupported")
    if not isinstance(raw_reasoning, dict):
        raise ValueError("OpenRouter reasoning metadata must be an object or null")

    mandatory = raw_reasoning.get("mandatory", False)
    if not isinstance(mandatory, bool):
        raise ValueError("OpenRouter reasoning.mandatory must be a boolean")

    if "supported_efforts" not in raw_reasoning:
        effort_support = "none"
        supported_efforts: tuple[str, ...] = ()
    elif raw_reasoning["supported_efforts"] is None:
        effort_support = "all"
        supported_efforts = ()
    else:
        raw_efforts = raw_reasoning["supported_efforts"]
        if not isinstance(raw_efforts, list):
            raise ValueError("OpenRouter reasoning.supported_efforts must be a non-empty known-value list or null")
        if (
            not raw_efforts
            or any(not isinstance(effort, str) or effort not in REASONING_EFFORT_VALUES for effort in raw_efforts)
            or len(set(raw_efforts)) != len(raw_efforts)
        ):
            raise ValueError("OpenRouter reasoning.supported_efforts must be a non-empty known-value list or null")
        effort_support = "allowlist"
        # OpenRouter lists efforts strongest-first; pickers render them in rank order.
        supported_efforts = tuple(effort for effort in REASONING_EFFORT_ORDER if effort in raw_efforts)

    supports_max_tokens = raw_reasoning.get("supports_max_tokens")
    if supports_max_tokens is not None and not isinstance(supports_max_tokens, bool):
        raise ValueError("OpenRouter reasoning.supports_max_tokens must be a boolean or null")
    default_effort = raw_reasoning.get("default_effort")
    if default_effort is not None and (
        not isinstance(default_effort, str) or default_effort not in REASONING_EFFORT_VALUES
    ):
        raise ValueError("OpenRouter reasoning.default_effort must be a known effort or null")

    return ReasoningCapabilities(
        state="mandatory" if mandatory else "supported",
        effort_support=effort_support,
        supported_efforts=supported_efforts,
        supports_max_tokens=supports_max_tokens,
        default_effort=default_effort,
        supports_enabled=True,
        supports_disabled=not mandatory,
    )


def test_curated_openrouter_reasoning_matches_openrouter_published_metadata() -> None:
    """Catches a curated OpenRouter route whose reasoning contract drifts from what OpenRouter publishes.

    The 2026-09-03 catalog marked every open-weight reasoning route (DeepSeek V4, GLM 5.2, Kimi K3,
    Qwen 3.7 Max, MiniMax M3) unsupported, so evals and chat refused their reasoning controls, and
    overclaimed selectable efforts on the mandatory-reasoning Qwen3 235B thinking route.
    """
    published = {
        entry["id"]: entry
        for fixture in (_OPENROUTER_FIXTURE, _OPENROUTER_RESTORED_FIXTURE)
        for entry in json.loads(fixture.read_text())["data"]
    }
    curated = [model_id for model_id in get_supported_model_ids() if model_id.startswith("openrouter/")]

    def published_reasoning(model_id: str) -> ReasoningCapabilities:
        entry = published.get(model_id.removeprefix("openrouter/"))
        if entry is None or "reasoning" not in entry["supported_parameters"]:
            return NO_REASONING_CONTROLS
        return _published_openrouter_reasoning(entry)

    assert {model_id: model_registry.get_code_model_spec(model_id).reasoning for model_id in curated} == {
        model_id: published_reasoning(model_id) for model_id in curated
    }


def test_curated_openrouter_prices_match_openrouter_published_pricing() -> None:
    """Catches a curated OpenRouter rate card that drifts from OpenRouter's published price (fixture 2026-09-27).

    OpenRouter settles on the provider receipt, but admission reserves from this rate card. The 2026-09-03 catalog
    priced DeepSeek V4 Flash/Pro at ~0.42x OpenRouter's price, so every hold, and with it the per-run and monthly
    caps, was ~2.4x too small; it also omitted the long-context tiers of Gemini 3.1 Pro, GPT-5.4 and Grok 4.3 and
    kept Nemotron 3 Nano after OpenRouter delisted it.
    """
    published = {
        entry["id"]: entry["pricing"]
        for fixture in (_OPENROUTER_FIXTURE, _OPENROUTER_RESTORED_FIXTURE)
        for entry in json.loads(fixture.read_text())["data"]
    }
    curated = [model_id for model_id in get_supported_model_ids() if model_id.startswith("openrouter/")]

    Prices = tuple[RateTable, dict[int, RateTable]]  # (standard, long-context tables by OpenRouter's min_prompt_tokens)

    def published_table(pricing: dict[str, Any]) -> RateTable:
        return {
            bucket: None if key not in pricing else Decimal(pricing[key]) * 1000
            for bucket, key in _OPENROUTER_PRICE_KEYS.items()
        }

    def published_prices(model_id: str) -> Prices | None:
        pricing = published.get(model_id.removeprefix("openrouter/"))
        if pricing is None:
            return None
        tiers = pricing.get("overrides", [])
        return published_table(pricing), {tier["min_prompt_tokens"]: published_table(tier) for tier in tiers}

    def snap(catalog: RateTable, reference: RateTable) -> RateTable:
        # Show the published price for a catalog price inside the tolerance, so a failure diff names only drift.
        def near(price: Decimal | None, published_price: Decimal | None) -> bool:
            return (
                price is not None
                and published_price is not None
                and abs(price - published_price) <= published_price * _OPENROUTER_PRICE_TOLERANCE
            )

        return {
            bucket: reference[bucket] if near(price, reference.get(bucket)) else price
            for bucket, price in catalog.items()
        }

    def catalog_prices(model_id: str) -> Prices:
        spec = model_registry.get_code_model_spec(model_id)
        standard, long_context = published_prices(model_id) or ({}, {})
        tiers = (
            {}
            if spec.long_context_token_threshold is None or spec.long_context_cost_per_1k_tokens is None
            else {spec.long_context_token_threshold: spec.long_context_cost_per_1k_tokens}
        )
        return snap(spec.cost_per_1k_tokens, standard), {
            threshold: snap(table, long_context.get(threshold, {})) for threshold, table in tiers.items()
        }

    assert {model_id: catalog_prices(model_id) for model_id in curated} == {
        model_id: published_prices(model_id) for model_id in curated
    }


def _assert_json_field_survives_model_spec(field_name: str, raw_value: object, actual_value: object) -> None:
    if field_name == "reasoning":
        assert isinstance(raw_value, dict)
        assert isinstance(actual_value, ReasoningCapabilities)
        for reasoning_field in fields(ReasoningCapabilities):
            expected = raw_value[reasoning_field.name]
            actual = getattr(actual_value, reasoning_field.name)
            if reasoning_field.name == "supported_efforts":
                assert tuple(expected) == actual
            else:
                assert expected == actual
        return
    if field_name in {"cost_per_1k_tokens", "long_context_cost_per_1k_tokens"}:
        if raw_value is None:
            assert actual_value is None
        else:
            assert isinstance(raw_value, dict)
            assert isinstance(actual_value, dict)
            assert actual_value == {
                key: None if value is None else Decimal(str(value)) for key, value in raw_value.items()
            }
        return
    if field_name in {
        "service_tier_cost_per_1k_tokens",
        "long_context_service_tier_cost_per_1k_tokens",
    }:
        if raw_value is None:
            assert actual_value is None
        else:
            assert isinstance(raw_value, dict)
            assert isinstance(actual_value, dict)
            assert actual_value == {
                tier: {key: None if value is None else Decimal(str(value)) for key, value in rates.items()}
                for tier, rates in raw_value.items()
            }
        return
    if field_name in {"supported_sampling_params", "supported_prompt_cache_ttls", "supported_openai_cache_retention"}:
        assert frozenset(raw_value) == actual_value
        return
    if field_name in {"supported_text_verbosity", "decision_question_types"} and raw_value is not None:
        assert tuple(raw_value) == actual_value
        return
    if is_dataclass(actual_value):
        assert raw_value == json.loads(json.dumps(asdict(actual_value)))
        return
    assert raw_value == actual_value


def test_static_catalog_explicitly_round_trips_every_model_spec_execution_field() -> None:
    payload = json.loads(model_registry._CODE_CATALOG_PATH.read_text(encoding="utf-8"))
    # Embedding capabilities belong to the separate embedding-model catalog.
    expected_fields = {item.name for item in fields(ModelSpec)} - {"embedding"}

    for model_id, entry in payload["models"].items():
        raw_spec = entry["spec"]
        assert set(raw_spec) == expected_fields, model_id
        loaded_spec = model_registry.get_code_model_spec(model_id)
        assert loaded_spec.embedding is None, model_id
        for field_name, raw_value in raw_spec.items():
            _assert_json_field_survives_model_spec(field_name, raw_value, getattr(loaded_spec, field_name))


@pytest.mark.parametrize(
    ("mutation", "error"),
    [
        (lambda spec: spec["cost_per_1k_tokens"].__setitem__("input", 0.125), "spec.cost_per_1k_tokens.input"),
        (lambda spec: spec.pop("default_temperature"), "spec.default_temperature"),
        (lambda spec: spec.__setitem__("default_temperature", 99), "temperature bounds must contain"),
        (lambda spec: spec["supported_sampling_params"].append(7), "spec.supported_sampling_params"),
        (lambda spec: spec["reasoning"].pop("supports_enabled"), "spec.reasoning.supports_enabled"),
        (lambda spec: spec.__setitem__("supports_tools", "yes"), "spec.supports_tools"),
        (
            lambda spec: spec.__setitem__("supports_json_object_response_format", "yes"),
            "spec.supports_json_object_response_format",
        ),
        (lambda spec: spec.__setitem__("top_p_max", True), "spec.top_p_max"),
        (lambda spec: spec.__setitem__("thinking_mechanism", "magic"), "spec.thinking_mechanism"),
        (lambda spec: spec.__setitem__("supported_text_verbosity", ["extreme"]), "spec.supported_text_verbosity"),
        (lambda spec: spec["cost_per_1k_tokens"].pop("cached"), "spec.cost_per_1k_tokens"),
        (lambda spec: spec["cost_per_1k_tokens"].__setitem__("discount", "0.1"), "spec.cost_per_1k_tokens"),
        (lambda spec: spec["cost_per_1k_tokens"].__setitem__("input", None), "spec.cost_per_1k_tokens.input"),
        (lambda spec: spec["cost_per_1k_tokens"].__setitem__("cached", "NaN"), "cost_per_1k_tokens.*cached"),
        (lambda spec: spec.__setitem__("context_window", -1), "spec.context_window"),
        (
            lambda spec: spec.__setitem__("long_context_token_threshold", 0),
            "spec.long_context_token_threshold",
        ),
        (lambda spec: spec.__setitem__("max_tokens", -1), "spec.max_tokens"),
        (lambda spec: spec.__setitem__("name", 123), "spec.name"),
        (lambda spec: spec.__setitem__("provider", " openai"), "spec.provider"),
        (lambda spec: spec.__setitem__("description", 123), "spec.description"),
        (lambda spec: spec.__setitem__("catalog_source", 123), "spec.catalog_source"),
        (lambda spec: spec.__setitem__("released_at", 123), "released_at"),
        (lambda spec: spec.__setitem__("released_at", "2026-02-30"), "released_at"),
        (
            lambda spec: spec.__setitem__(
                "long_context_cost_per_1k_tokens",
                {"input": "0.1", "output": "0.2", "cached": None},
            ),
            "spec.long_context_cost_per_1k_tokens.cache_write",
        ),
        (
            lambda spec: spec.__setitem__(
                "service_tier_cost_per_1k_tokens",
                {"batch": {"input": "0.1", "output": None, "cached": None, "cache_write": None}},
            ),
            "spec.service_tier_cost_per_1k_tokens.batch.output",
        ),
        (
            lambda spec: spec.__setitem__(
                "long_context_service_tier_cost_per_1k_tokens",
                {" batch": {"input": "0.1", "output": "0.2", "cached": None, "cache_write": None}},
            ),
            "spec.long_context_service_tier_cost_per_1k_tokens. batch",
        ),
        (
            lambda spec: spec.__setitem__(
                "long_context_service_tier_cost_per_1k_tokens",
                {"priority": {"input": "0.1", "output": "0.2", "cached": None}},
            ),
            "spec.long_context_service_tier_cost_per_1k_tokens.priority.cache_write",
        ),
    ],
)
def test_static_catalog_fails_closed_for_missing_or_malformed_execution_metadata(
    tmp_path: Path,
    mutation,
    error: str,
) -> None:
    payload = json.loads(model_registry._CODE_CATALOG_PATH.read_text(encoding="utf-8"))
    spec = payload["models"]["openai/gpt-5.4"]["spec"]
    mutation(spec)
    invalid_path = tmp_path / "models.json"
    invalid_path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(RuntimeError, match=error):
        model_registry._load_static_code_catalog(invalid_path)


@pytest.mark.parametrize("default_enabled", [None, "true", 1])
def test_static_catalog_requires_boolean_default_enabled(tmp_path: Path, default_enabled) -> None:
    payload = json.loads(model_registry._CODE_CATALOG_PATH.read_text(encoding="utf-8"))
    entry = payload["models"]["openai/gpt-5.4"]
    if default_enabled is None:
        del entry["default_enabled"]
    else:
        entry["default_enabled"] = default_enabled
    invalid_path = tmp_path / "models.json"
    invalid_path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(RuntimeError, match="default_enabled"):
        model_registry._load_static_code_catalog(invalid_path)


@pytest.mark.parametrize(
    ("aliases", "error"),
    [
        (None, "aliases"),
        (["gpt-5.4 "], "aliases"),
        (["openai/gpt-5.5"], "alias 'openai/gpt-5.5' is not unique"),
        (["openai/gpt-5.5-2026-04-23"], "alias 'openai/gpt-5.5-2026-04-23' is not unique"),
    ],
)
def test_static_catalog_requires_unique_explicit_aliases(tmp_path: Path, aliases, error: str) -> None:
    payload = json.loads(model_registry._CODE_CATALOG_PATH.read_text(encoding="utf-8"))
    entry = payload["models"]["openai/gpt-5.4"]
    if aliases is None:
        del entry["aliases"]
    else:
        entry["aliases"] = aliases
    invalid_path = tmp_path / "models.json"
    invalid_path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(RuntimeError, match=error):
        model_registry._load_static_code_catalog(invalid_path)


def test_static_catalog_digest_changes_with_a_financial_fact(tmp_path: Path) -> None:
    payload = json.loads(model_registry._CODE_CATALOG_PATH.read_text(encoding="utf-8"))
    payload["models"]["openai/gpt-5.4"]["spec"]["cost_per_1k_tokens"]["input"] = "999"
    changed_path = tmp_path / "models.json"
    changed_path.write_text(json.dumps(payload), encoding="utf-8")

    _specs, _metadata, changed_digest = model_registry._load_static_code_catalog(changed_path)

    assert changed_digest != model_registry.get_code_catalog_digest()


def test_static_catalog_rejects_incomplete_required_pricing(tmp_path: Path) -> None:
    payload = json.loads(model_registry._CODE_CATALOG_PATH.read_text(encoding="utf-8"))
    del payload["models"]["openai/gpt-5.4"]["spec"]["cost_per_1k_tokens"]["input"]
    invalid_path = tmp_path / "models.json"
    invalid_path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(RuntimeError, match="spec.cost_per_1k_tokens.input"):
        model_registry._load_static_code_catalog(invalid_path)


def test_static_replacement_targets_appear_in_the_agentflow_catalog(monkeypatch) -> None:
    source_id = "openai/gpt-5.5"
    replacement_id = "openai/gpt-5.5-pro"
    from agentflow_core.extensions.contributions import extension_contribution_registry

    monkeypatch.setattr(
        extension_contribution_registry, "platform_model_replacements", lambda: {source_id: replacement_id}
    )
    assert replacement_id in get_model_catalog_ids(agent_invocable=True)


def test_reasoning_capable_models_support_the_declared_default_effort() -> None:
    for model_id in get_supported_model_ids():
        spec = get_model_spec(model_id)
        assert spec is not None
        if spec.reasoning is not None and spec.reasoning.state in {"supported", "mandatory"}:
            default_effort = spec.reasoning.default_effort
            if spec.reasoning.effort_support == "allowlist":
                assert default_effort in spec.reasoning.supported_efforts, model_id


def test_gpt_55_pro_rejects_unsupported_lower_reasoning_effort() -> None:
    spec = get_model_spec("openai/gpt-5.5-pro")
    assert spec is not None and spec.reasoning.default_effort == "medium"
    with pytest.raises(ReasoningNotSupportedError, match="reasoning effort 'low' is not supported"):
        resolve_reasoning(ReasoningConfig.from_effort("low"), spec)
    with pytest.raises(ReasoningNotSupportedError, match="cannot be disabled"):
        resolve_reasoning(ReasoningConfig.from_effort("none"), spec)


def test_reasoning_capabilities_reject_an_empty_effort_allowlist() -> None:
    """An empty allowlist is not "no controls" — it is malformed metadata."""
    with pytest.raises(ValueError, match="must declare at least one supported reasoning effort"):
        ReasoningCapabilities.from_supported_efforts([])

    with pytest.raises(ValueError, match="allowlists must not be empty"):
        ReasoningCapabilities(state="supported", effort_support="allowlist", supported_efforts=())


def test_supported_models_have_iso_release_dates() -> None:
    invalid_model_ids: list[str] = []

    for model_id in get_supported_model_ids():
        spec = get_model_spec(model_id)
        if spec is None or spec.released_at is None:
            invalid_model_ids.append(model_id)
            continue
        try:
            date.fromisoformat(spec.released_at)
        except ValueError:
            invalid_model_ids.append(model_id)

    assert invalid_model_ids == []


def test_every_curated_agent_model_declares_tool_support() -> None:
    assert [model_id for model_id in get_supported_model_ids() if not supports_tools(model_id)] == []
    assert supports_tools("openai/not-a-model") is False


def test_text_verbosity_maps_only_for_supported_models() -> None:
    assert map_text_verbosity_for_model("low", "openai/gpt-5.4-mini") == "low"
    assert map_text_verbosity_for_model("high", "anthropic/claude-sonnet-4-6") is None

    with pytest.raises(ValueError, match="verbosity='LOW' is invalid"):
        map_text_verbosity_for_model("LOW", "openai/gpt-5.4-mini")

    with pytest.raises(ValueError, match="verbosity='max' is invalid"):
        map_text_verbosity_for_model("max", "openai/gpt-5.4-mini")


def test_unknown_reasoning_effort_is_rejected_at_the_config_boundary() -> None:
    with pytest.raises(ValueError, match="reasoning effort must be one of"):
        ReasoningConfig.from_effort("turbo")


def test_gpt_54_keeps_current_long_context_pricing() -> None:
    spec = get_model_spec("openai/gpt-5.4")

    assert spec is not None
    assert spec.long_context_token_threshold == 272_000
    assert spec.long_context_cost_per_1k_tokens == _rates(
        input="0.005",
        output="0.0225",
        cached="0.0005",
        cache_write=None,
    )


def test_gemini_models_use_litellm_route_ids_but_google_provider() -> None:
    supported = get_supported_model_ids()

    assert "gemini/gemini-3.5-flash" in supported
    assert "gemini/gemini-3.1-flash-lite" in supported
    assert "gemini/gemini-3.1-flash-lite-preview" not in supported
    assert "gemini/gemini-3.5-flash-lite" in supported
    assert "google/gemini-3.5-flash-lite" not in supported
    assert get_model_provider("gemini/gemini-3.5-flash-lite") == "google"
    assert get_model_provider("gemini/gemini-3.5-flash") == "google"
    assert get_model_provider("gemini/gemini-3.1-pro-preview") == "google"
    assert get_model_provider("gemini/some-new-model") == "google"

    gemini_35 = get_model_spec("gemini/gemini-3.5-flash")
    assert gemini_35 is not None
    assert gemini_35.cost_per_1k_tokens == _rates(
        input="0.0015",
        output="0.009",
        cached="0.00015",
        cache_write=None,
    )


def test_current_grok_models_are_registered_with_pricing_and_reasoning() -> None:
    supported = get_supported_model_ids()

    assert "xai/grok-4.3" in supported
    assert "xai/grok-4.20" in supported
    assert "xai/grok-4.20-non-reasoning" in supported
    assert "xai/grok-4.20-multi-agent" in supported
    assert "xai/grok-4.20-0309-reasoning" in supported
    assert "xai/grok-4.20-0309-non-reasoning" in supported
    assert "xai/grok-4.20-multi-agent-0309" in supported

    grok_43 = get_model_spec("xai/grok-4.3")
    assert grok_43 is not None
    assert grok_43.provider == "xai"
    assert grok_43.context_window == 1_000_000
    assert grok_43.supports_vision is True
    assert grok_43.cost_per_1k_tokens == _rates(
        input="0.00125",
        output="0.0025",
        cached="0.0002",
        cache_write=None,
    )
    assert _flat_effort(grok_43, "none") is None
    assert _flat_effort(grok_43, "high") == "high"

    grok_multi_agent = get_model_spec("xai/grok-4.20-multi-agent")
    assert grok_multi_agent is not None
    assert grok_multi_agent.context_window == 1_000_000
    assert _flat_effort(grok_multi_agent, "xhigh") == "xhigh"
    assert _flat_effort(get_model_spec("xai/grok-4.20-multi-agent-0309"), "xhigh") == "xhigh"

    for built_in_reasoning in ("xai/grok-4.20", "xai/grok-4.20-0309-reasoning"):
        spec = get_model_spec(built_in_reasoning)
        assert spec is not None
        assert request_reasoning_efforts(spec.reasoning) is None
        with pytest.raises(ReasoningNotSupportedError, match="does not expose an effort selector"):
            resolve_reasoning(ReasoningConfig.from_effort("low"), spec)

    for non_reasoning in ("xai/grok-4.20-non-reasoning", "xai/grok-4.20-0309-non-reasoning"):
        with pytest.raises(ReasoningNotSupportedError, match="cannot prove support"):
            resolve_reasoning(ReasoningConfig.from_effort("high"), get_model_spec(non_reasoning))
    assert "xai/grok-4.3-beta" not in supported


def test_current_anthropic_sonnet_is_registered_with_exact_id() -> None:
    supported = get_supported_model_ids()

    assert "anthropic/claude-sonnet-4-6" in supported
    assert "anthropic/claude-sonnet-4-6-20260217" not in supported

    spec = get_model_spec("anthropic/claude-sonnet-4-6")
    assert spec is not None
    assert spec.context_window == 1_000_000
    assert spec.max_tokens == 64_000
    assert spec.cost_per_1k_tokens == _rates(input="0.003", output="0.015", cached="0.0003", cache_write="0.00375")
    assert spec.released_at == "2026-02-17"


def test_anthropic_and_gemini_resolve_their_declared_reasoning_efforts() -> None:
    assert _flat_effort(get_model_spec("anthropic/claude-sonnet-4-5-20250929"), "medium") == "medium"
    assert _flat_effort(get_model_spec("bedrock/anthropic.claude-sonnet-5-5"), "high") == "high"
    assert _flat_effort(get_model_spec("anthropic/claude-opus-4-8"), "medium") == "medium"
    assert _flat_effort(get_model_spec("anthropic/claude-opus-4-8"), "xhigh") == "xhigh"
    assert _flat_effort(get_model_spec("gemini/gemini-3.5-flash"), "none") is None
    assert _flat_effort(get_model_spec("gemini/gemini-3.5-flash"), "low") == "low"
    with pytest.raises(ReasoningNotSupportedError, match="reasoning effort 'xhigh' is not supported"):
        resolve_reasoning(ReasoningConfig.from_effort("xhigh"), get_model_spec("gemini/gemini-3.5-flash"))


def test_model_registry_declares_strict_json_schema_support() -> None:
    assert supports_json_schema_response_format("openai/gpt-5.5") is True
    assert supports_json_schema_response_format("xai/grok-4.3") is True
    assert supports_json_schema_response_format("gemini/gemini-3.5-flash") is True
    assert supports_json_schema_response_format("anthropic/claude-opus-4-8") is True
    assert supports_json_schema_response_format("openrouter/openai/gpt-oss-safeguard-20b") is True
    assert supports_json_schema_response_format("deepseek/deepseek-chat") is False


def test_openrouter_curated_models_are_owned_by_openrouter() -> None:
    openrouter_models = [model_id for model_id in get_supported_model_ids() if model_id.startswith("openrouter/")]

    assert openrouter_models
    assert all(get_model_provider(model_id) == "openrouter" for model_id in openrouter_models)
    spec = get_model_spec("openrouter/openai/gpt-5.4-nano")
    assert spec is not None
    assert spec.provider == "openrouter"
    assert spec.thinking_mechanism is None
    assert supports_json_schema_response_format("openrouter/openai/gpt-5.4-nano") is True
    assert get_model_provider("openrouter/openai/gpt-5.4-nano") == "openrouter"
    assert get_canonical_model_id("openrouter/openai/gpt-5.4-nano") == "openrouter/openai/gpt-5.4-nano"
    assert get_canonical_model_id("openai/gpt-5.4-nano") == "openai/gpt-5.4-nano"


def test_display_model_ids_sort_anthropic_newest_first() -> None:
    anthropic_models = [
        model_id
        for model_id in sort_model_ids_for_display(get_supported_model_ids())
        if get_model_provider(model_id) == "anthropic"
    ]

    assert anthropic_models == [
        "anthropic/claude-fable-5-2",
        "anthropic/claude-haiku-5-5",
        "anthropic/claude-sonnet-5-5",
        "anthropic/claude-opus-5-5",
        "anthropic/claude-fable-5-1",
        "anthropic/claude-opus-5",
        "anthropic/claude-sonnet-5",
        "anthropic/claude-fable-5",
        "anthropic/claude-mythos-5",
        "anthropic/claude-opus-4-8",
        "anthropic/claude-opus-4-7",
        "anthropic/claude-sonnet-4-6",
        "anthropic/claude-opus-4-6",
        "anthropic/claude-opus-4-5-20251101",
        "anthropic/claude-haiku-4-5-20251001",
        "anthropic/claude-sonnet-4-5-20250929",
    ]


def test_display_model_ids_sort_grok_families_newest_first() -> None:
    xai_models = [
        model_id
        for model_id in sort_model_ids_for_display(get_supported_model_ids())
        if get_model_provider(model_id) == "xai"
    ]

    assert xai_models.index("xai/grok-4.3") < xai_models.index("xai/grok-4.20")
    assert xai_models.index("xai/grok-4.20") < xai_models.index("xai/grok-4.20-0309-reasoning")
    assert xai_models.index("xai/grok-4.20-0309-reasoning") < xai_models.index("xai/grok-4-1-fast-reasoning")
    assert xai_models.index("xai/grok-4-1-fast-reasoning") < xai_models.index("xai/grok-4")
    assert xai_models.index("xai/grok-4") < xai_models.index("xai/grok-3")
    assert xai_models.index("xai/grok-3") < xai_models.index("xai/grok-3-mini")


def test_old_google_gemini_model_ids_are_not_supported() -> None:
    assert is_supported_model("google/gemini-3.5-flash-lite") is False
    assert get_model_spec("google/gemini-3.5-flash-lite") is None
    assert get_model_spec("gemini/gemini-3-pro-preview") is None
    assert get_model_spec("gemini/gemini-3.1-flash-lite-preview") is None
    assert get_model_spec("gemini/gemini-3.5-flash-preview") is None


def test_normalize_supported_model_id_rejects_stringified_null() -> None:
    assert normalize_supported_model_id(None) is None
    assert normalize_supported_model_id("openai/gpt-5.4") == "openai/gpt-5.4"

    with pytest.raises(ValueError, match="leading or trailing whitespace"):
        normalize_supported_model_id(" openai/gpt-5.4 ")

    with pytest.raises(ValueError, match="Unsupported model override 'null'"):
        normalize_supported_model_id("null", field_name="model override")


def test_build_llm_config_validates_model_ids() -> None:
    assert build_llm_config({"model": "openai/gpt-5.4-mini", "temperature": 1.0, "max_tokens": None}) == {
        "model": "openai/gpt-5.4-mini",
        "temperature": 1.0,
    }

    with pytest.raises(ValueError, match="leading or trailing whitespace"):
        build_llm_config({"model": " openai/gpt-5.4-mini "})

    with pytest.raises(ValueError, match="Unsupported llm_config.model 'null'"):
        build_llm_config({"model": "null"})

    assert build_llm_config({"model": None, "temperature": 0.7}) == {"temperature": 0.7}


def test_patch_preserves_historical_temperature_until_explicitly_replaced() -> None:
    saved = {"model": "anthropic/claude-sonnet-4-6", "temperature": 1.9}
    with pytest.raises(ValueError, match="temperature must be between"):
        build_llm_config(saved)
    assert apply_llm_config_update(saved, {"max_tokens": 1000}) == {**saved, "max_tokens": 1000}
    with pytest.raises(ValueError, match="temperature must be between"):
        apply_llm_config_update(saved, {"temperature": 1.8})
    assert apply_llm_config_update(saved, {"temperature": None}) == {"model": saved["model"]}


def test_build_llm_config_validates_max_tokens() -> None:
    assert build_llm_config({"max_tokens": 2048}) == {"max_tokens": 2048}
    assert (
        build_llm_config(
            {
                "model": "openai/gpt-5.4-mini",
                "temperature": 1,
                "max_tokens": 128_000,
            }
        )["max_tokens"]
        == 128_000
    )

    for invalid in (0, -1, True, False, 2.5, "2048"):
        with pytest.raises(ValueError, match="llm_config.max_tokens must be"):
            build_llm_config({"max_tokens": invalid})

    with pytest.raises(ValueError, match="cannot exceed 128000"):
        build_llm_config(
            {
                "model": "openai/gpt-5.4-mini",
                "temperature": 1,
                "max_tokens": 128_001,
            }
        )

    # max_tokens supplied via defaults is validated too.
    with pytest.raises(ValueError, match="llm_config.max_tokens must be"):
        build_llm_config({}, defaults={"max_tokens": 0})


def test_build_llm_config_validates_generation_knobs() -> None:
    assert build_llm_config(
        {
            "reasoning": {"mode": "effort", "effort": "high"},
            "top_p": 0.9,
            "frequency_penalty": -0.25,
            "presence_penalty": 1,
        }
    ) == {
        "reasoning": {"mode": "effort", "effort": "high"},
        "top_p": 0.9,
        "frequency_penalty": -0.25,
        "presence_penalty": 1,
    }

    invalid_configs = [
        ({"unknown": True}, "unsupported keys"),
        ({"reasoning_effort": "high"}, "unsupported keys: reasoning_effort"),
        ({"reasoning": {"mode": "effort", "effort": "turbo"}}, "reasoning is invalid"),
        ({"top_p": 1.5}, "top_p must be between 0 and 1"),
        ({"frequency_penalty": -2.5}, "frequency_penalty must be between -2 and 2"),
        ({"presence_penalty": True}, "presence_penalty must be a number"),
    ]
    for config, match in invalid_configs:
        with pytest.raises(ValueError, match=match):
            build_llm_config(config)


@pytest.mark.parametrize(
    "model",
    [
        "anthropic/claude-sonnet-4-6",
        "bedrock/anthropic.claude-sonnet-5-5",
        "gemini/gemini-3.5-flash-lite",
        "openrouter/meta-llama/llama-3.3-70b-instruct",
        "openrouter/deepseek/deepseek-v4-flash",
        "openrouter/deepseek/deepseek-v4-pro",
        "openrouter/minimax/minimax-m3",
        "openrouter/moonshotai/kimi-k3",
        "openrouter/qwen/qwen3-235b-a22b-thinking-2507",
        "openrouter/z-ai/glm-5.2",
        "xai/grok-4-1-fast-non-reasoning",
        "openrouter/x-ai/grok-4.3",
    ],
)
def test_agent_json_object_settings_reject_incompatible_models_and_partial_updates(model: str) -> None:
    response_format = {"type": "json_object"}
    supported = {"model": "openai/gpt-5.4-mini", "response_format": response_format}
    with pytest.raises(ValueError, match="does not support JSON object"):
        build_llm_config({"model": model, "response_format": response_format})
    with pytest.raises(ValueError, match="does not support JSON object"):
        apply_llm_config_update(supported, {"model": model})
    with pytest.raises(ValueError, match="does not support JSON object"):
        apply_llm_config_update({"model": model}, {"response_format": response_format})
    assert apply_llm_config_update(supported, {"model": model, "response_format": None}) == {"model": model}
    assert apply_llm_config_update({"model": model, "response_format": response_format}, {"response_format": None}) == {
        "model": model
    }


def test_build_llm_config_validates_agent_response_format(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    response_format = strict_json_schema(
        "agent_response",
        properties={"answer": {"type": "string"}},
    )

    assert build_llm_config(
        {
            "model": "openai/gpt-5.4-mini",
            "response_format": response_format,
        }
    ) == {
        "model": "openai/gpt-5.4-mini",
        "response_format": response_format,
    }
    assert build_llm_config({"response_format": None}) == {}

    monkeypatch.setattr(
        "agentflow_core.llm.model_registry.supports_json_schema_response_format",
        lambda _model: False,
    )
    with pytest.raises(ValueError, match="does not support strict JSON Schema"):
        build_llm_config(
            {
                "model": "openai/gpt-5.4-mini",
                "response_format": response_format,
            }
        )

    assert build_llm_config(
        {
            "model": "openai/gpt-5.4-mini",
            "response_format": {"type": "json_object"},
        }
    ) == {
        "model": "openai/gpt-5.4-mini",
        "response_format": {"type": "json_object"},
    }


def test_apply_llm_config_update_enforces_partial_patch_contract() -> None:
    response_format = strict_json_schema(
        "agent_response",
        properties={"answer": {"type": "string"}},
    )
    existing = {
        "model": "openai/gpt-5.4-mini",
        "temperature": 0.2,
        "max_tokens": 9000,
        "response_format": response_format,
    }

    assert apply_llm_config_update(
        existing,
        {"response_format": None, "max_tokens": None},
    ) == {
        "model": "openai/gpt-5.4-mini",
        "temperature": 0.2,
    }

    with pytest.raises(ValueError, match="unsupported keys"):
        apply_llm_config_update(existing, {"unknown": None})
    assert "model" not in apply_llm_config_update(existing, {"model": None})


def test_supported_model_id_type_alias_validates_and_advertises_enum() -> None:
    class Request(BaseModel):
        model: SupportedModelId | None = None

    assert Request(model="openai/gpt-5.4").model == "openai/gpt-5.4"

    model_schema = Request.model_json_schema()["properties"]["model"]
    enum_values = next(option["enum"] for option in model_schema["anyOf"] if "enum" in option)
    assert enum_values == get_supported_model_ids()

    with pytest.raises(ValidationError, match="Unsupported model 'gpt-4.1'"):
        Request(model="gpt-4.1")

    with pytest.raises(ValidationError, match="leading or trailing whitespace"):
        Request(model=" openai/gpt-5.4 ")


@pytest.mark.parametrize(
    "model", ["openai/gpt-image-2.6-flare", "openai/gpt-image-2.6-sunburst", "gemini/gemini-3.1-flash-image"]
)
def test_image_models_are_not_accepted_as_agent_chat_models(model):
    with pytest.raises(ValueError, match="must be a chat model"):
        build_llm_config({"model": model})


def test_shut_down_image_model_cannot_be_selected():
    """A model retirement must remove both the canonical route and its old snapshot aliases from selection."""
    for model in ("openai/gpt-image-1.5", "openai/gpt-image-1.5-2025-12-16"):
        with pytest.raises(ValueError, match="does not support image generation"):
            model_registry.validate_image_generation_model_id(model)
