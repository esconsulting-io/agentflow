from __future__ import annotations

from dataclasses import asdict, fields, is_dataclass
from datetime import date
from decimal import Decimal
from hashlib import sha256
import importlib.util
import json
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ValidationError
import pytest

from config.settings import DEFAULT_AGENT_LLM_MODEL, DEFAULT_TOOL_LLM_MODEL
from framework.llm import model_catalog
import framework.llm.model_registry as model_registry
from framework.llm.model_registry import (
    NO_REASONING_CONTROLS,
    LLMGenerationConfig,
    ModelSpec,
    RateTable,
    ReasoningCapabilities,
    ReasoningConfig,
    ReasoningNotSupportedError,
    SupportedModelId,
    apply_llm_config_update,
    build_llm_config,
    clear_spec_overrides,
    encode_openrouter_reasoning,
    encode_openrouter_reasoning_visibility,
    get_agentflow_model_catalog_ids,
    get_canonical_model_id,
    get_default_reasoning_effort,
    get_model_provider,
    get_model_spec,
    get_published_batch_rates,
    get_supported_embedding_model_ids,
    get_supported_model_ids,
    get_supported_model_ids_for_display,
    is_supported_model,
    map_text_verbosity_for_model,
    normalize_supported_model_id,
    resolve_reasoning,
    sampling_constraints_payload,
    set_catalog_model_specs,
    set_model_catalog_ready,
    supports_json_schema_response_format,
    supports_tools,
    supports_top_p,
    validate_llm_config_update,
)
from framework.llm.response_formats import strict_json_schema

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _rates(**rates: str | None) -> dict[str, Decimal | None]:
    """Build an expected rate table; ``None`` states an unpublished bucket."""
    return {name: None if value is None else Decimal(value) for name, value in rates.items()}


def _legacy_effort(spec: ModelSpec | None, effort: str) -> str | None:
    """The effort a legacy ``reasoning_effort`` value resolves to for one model.

    ``"none"`` resolves to a disabled decision that carries no effort, which is
    why these assertions expect ``None`` rather than the literal string.
    """
    return resolve_reasoning(ReasoningConfig.from_legacy(effort), spec).effective_effort


def test_published_batch_rates_preserve_provider_specific_source_contracts() -> None:
    openai_short, openai_long = get_published_batch_rates("openai/gpt-5.6-sol")
    assert openai_short == _rates(input="0.002", output="0.01", cached="0.0002", cache_write=None)
    assert openai_long == _rates(input="0.004", output="0.015", cached="0.0004", cache_write=None)

    anthropic_short, anthropic_long = get_published_batch_rates("anthropic/claude-sonnet-5")
    assert anthropic_short == _rates(input="0.001", output="0.005", cached="0.0001", cache_write="0.00125")
    assert anthropic_long is None

    # Google's Batch tables discount input/output while cache reads stay at the
    # Standard rate. AgentFlow never creates Gemini cached-content resources, so
    # there is no cache-creation operation to price at any tier.
    google_short, google_long = get_published_batch_rates("gemini/gemini-2.5-pro")
    assert google_short == _rates(input="0.000625", output="0.005", cached="0.000125", cache_write=None)
    assert google_long == _rates(input="0.00125", output="0.0075", cached="0.00025", cache_write=None)

    assert get_published_batch_rates("gemini/gemini-3.5-flash") == (None, None)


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
    normal = get_model_spec("gemini/gemini-2.5-pro")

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
        "enabled": True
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

    unsupported_model = get_model_spec("bedrock/anthropic.claude-3-5-sonnet-20241022-v2:0")
    assert unsupported_model is not None
    disabled = resolve_reasoning(ReasoningConfig(mode="disabled"), unsupported_model)
    assert disabled.reason == "disabled_unsupported"
    # A legacy "none" against a model with no reasoning controls is accepted and
    # carries no effort to the provider — it must not become a rejection.
    assert disabled.effective_effort is None
    unknown = resolve_reasoning(ReasoningConfig.from_legacy("none"), get_model_spec("provider/unknown-model"))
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


def test_openrouter_reasoning_capabilities_do_not_require_a_gateway_default_effort() -> None:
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

    try:
        set_catalog_model_specs(overrides={model_id: spec}, discovered={}, snapshot_id="test:openrouter-no-default")
        effective = get_model_spec(model_id)
        assert effective is not None
        assert effective.reasoning is not None
        assert effective.reasoning.default_effort is None
    finally:
        clear_spec_overrides()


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
        "anthropic/claude-fable-5-1",
        "anthropic/claude-opus-5-5",
        "anthropic/claude-sonnet-5-5",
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
        if spec.supported_sampling_params == model_registry.SAMPLING_PARAMS_WITHOUT_TOP_P
    }

    assert actual_without_top_p == expected_without_top_p
    nano = get_model_spec("openai/gpt-5.4-nano")
    assert nano is not None
    assert nano.supported_sampling_params == model_registry.ALL_SAMPLING_PARAMS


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
        assert model_id not in model_registry.DEFAULT_ENABLED_MODEL_IDS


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
        assert model_id not in model_registry.DEFAULT_ENABLED_MODEL_IDS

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
    spec = get_model_spec(DEFAULT_TOOL_LLM_MODEL)

    assert spec is not None
    assert DEFAULT_TOOL_LLM_MODEL == "openai/gpt-5.4-mini"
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


def test_top_p_value_obeys_effective_model_range() -> None:
    model_id = "openrouter/test/restricted-top-p"
    set_catalog_model_specs(
        overrides={},
        discovered={
            model_id: ModelSpec(
                name="Restricted Top P",
                context_window=128000,
                provider="openrouter",
                supported_sampling_params=frozenset({"top_p"}),
                top_p_min=0.99,
                top_p_max=1.0,
                top_p_max_inclusive=False,
                released_at="2026-09-01",
                catalog_source="openrouter",
            )
        },
        snapshot_id="test:restricted-top-p",
    )
    try:
        assert build_llm_config({"model": model_id, "top_p": 0.99})["top_p"] == 0.99
        with pytest.raises(ValueError, match="outside the supported range"):
            build_llm_config({"model": model_id, "top_p": 0.8})
        with pytest.raises(ValueError, match="outside the supported range"):
            LLMGenerationConfig(model=model_id, top_p=1.0)
    finally:
        clear_spec_overrides()


def test_patching_reasoning_drops_a_stored_legacy_reasoning_effort() -> None:
    """A config persisted before ``reasoning`` existed must stay patchable.

    Without this, ``build_llm_config`` rejected the merge as "both supplied" and
    the stored config could never be moved onto the canonical field — a real,
    finite migration boundary, not an open-ended compatibility alias.
    """
    stored = {"model": "openai/gpt-5.5", "reasoning_effort": "low", "max_tokens": 2048}

    merged = apply_llm_config_update(stored, {"reasoning": {"mode": "effort", "effort": "high"}})

    assert "reasoning_effort" not in merged
    assert merged["reasoning"] == {"mode": "effort", "effort": "high"}
    assert merged["max_tokens"] == 2048


def test_supplying_both_reasoning_shapes_in_one_patch_is_still_rejected() -> None:
    with pytest.raises(ValueError, match="cannot both be supplied"):
        apply_llm_config_update(
            {"model": "openai/gpt-5.5"},
            {"reasoning": {"mode": "effort", "effort": "high"}, "reasoning_effort": "low"},
        )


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
    assert is_supported_model(DEFAULT_AGENT_LLM_MODEL)


def test_static_catalog_remains_ready_without_dynamic_overlay() -> None:
    set_model_catalog_ready(False)
    try:
        assert get_agentflow_model_catalog_ids()
        assert model_registry.is_model_catalog_candidate(DEFAULT_AGENT_LLM_MODEL) is True
    finally:
        clear_spec_overrides()


def test_static_catalog_defaults_ready_in_a_fresh_process() -> None:
    """A cold process serves validated code candidates without a catalog refresh."""
    module_spec = importlib.util.spec_from_file_location(
        "model_registry_fresh_default",
        Path(model_registry.__file__),
    )
    assert module_spec is not None and module_spec.loader is not None
    fresh = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(fresh)

    assert fresh._CATALOG_READY is False
    assert fresh.is_model_catalog_ready() is True
    assert fresh.get_agentflow_model_catalog_ids()
    assert fresh.get_model_access_catalog_ids()
    assert fresh.is_model_catalog_candidate(DEFAULT_AGENT_LLM_MODEL) is True
    assert fresh.is_catalog_model(DEFAULT_AGENT_LLM_MODEL) is False

    # Clearing dynamic enrichment cannot erase the code-owned catalog.
    fresh.set_model_catalog_ready(True)
    fresh.clear_spec_overrides()
    assert fresh._CATALOG_READY is False
    assert fresh.is_model_catalog_ready() is True
    assert fresh.get_agentflow_model_catalog_ids()


def test_static_catalog_is_the_runtime_candidate_registry() -> None:
    assert get_supported_model_ids() == [
        model for model in model_registry._CANONICAL_REGISTRY if model_registry.get_model_category(model) == "chat"
    ]
    assert set(model_registry.get_image_generation_model_ids()).isdisjoint(get_supported_model_ids())
    assert get_model_spec(DEFAULT_AGENT_LLM_MODEL) == model_registry._CANONICAL_REGISTRY[DEFAULT_AGENT_LLM_MODEL]


def test_static_catalog_digest_and_pi_provenance_are_verifiable() -> None:
    catalog_path = Path(model_registry.__file__).with_name("catalog") / "models.json"
    payload = json.loads(catalog_path.read_text(encoding="utf-8"))
    normalized_models = json.dumps(payload["models"], sort_keys=True, separators=(",", ":")).encode()

    assert sha256(normalized_models).hexdigest() == payload["content_sha256"]
    assert model_registry.get_code_catalog_digest() == payload["content_sha256"]
    assert payload["source"]["git_revision"] == "781152fc24841dc54b22284514604048ebe5e2c9"
    assert payload["source"]["package_sha256"] == "511a16f004f6431d79ea4c153fa0ea5d1b56e852c2b52f0fb5dbcb9a53aab7bc"
    assert payload["source"]["license"] == "MIT"
    license_bytes = catalog_path.with_name(payload["source"]["attribution_file"]).read_bytes()
    assert sha256(license_bytes).hexdigest() == payload["source"]["license_sha256"]
    assert license_bytes.startswith(b"MIT License")


# OpenRouter's GET /api/v1/models as published on 2026-09-27 (reasoning metadata and per-token pricing).
_OPENROUTER_FIXTURE = Path(__file__).parents[2] / "fixtures" / "openrouter_catalog_models_20260927.json"
# OpenRouter publishes exact per-token decimals and the catalog stores their exact x1000 shift; the slack only
# absorbs a non-terminating price (e.g. Gemini 3.5 Flash cache writes, $1/12 per million tokens) written shorter.
_OPENROUTER_PRICE_TOLERANCE = Decimal("0.001")
_OPENROUTER_PRICE_KEYS = {
    "input": "prompt",
    "output": "completion",
    "cached": "input_cache_read",
    "cache_write": "input_cache_write",
}


def test_curated_openrouter_reasoning_matches_openrouter_published_metadata() -> None:
    """Catches a curated OpenRouter route whose reasoning contract drifts from what OpenRouter publishes.

    The 2026-09-03 catalog marked every open-weight reasoning route (DeepSeek V4, GLM 5.2, Kimi K3,
    Qwen 3.7 Max, MiniMax M3) unsupported, so evals and chat refused their reasoning controls, and
    overclaimed selectable efforts on the mandatory-reasoning Qwen3 235B thinking route.
    """
    published = {entry["id"]: entry for entry in json.loads(_OPENROUTER_FIXTURE.read_text())["data"]}
    curated = [model_id for model_id in get_supported_model_ids() if model_id.startswith("openrouter/")]

    def published_reasoning(model_id: str) -> ReasoningCapabilities:
        entry = published.get(model_id.removeprefix("openrouter/"))
        if entry is None or "reasoning" not in entry["supported_parameters"]:
            return NO_REASONING_CONTROLS
        return model_catalog._openrouter_reasoning_capabilities(entry)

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
    published = {entry["id"]: entry["pricing"] for entry in json.loads(_OPENROUTER_FIXTURE.read_text())["data"]}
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
    if field_name in {"supported_sampling_params", "supported_prompt_cache_ttls"}:
        assert frozenset(raw_value) == actual_value
        return
    if field_name == "supported_text_verbosity" and raw_value is not None:
        assert tuple(raw_value) == actual_value
        return
    if is_dataclass(actual_value):
        assert raw_value == json.loads(json.dumps(asdict(actual_value)))
        return
    assert raw_value == actual_value


def test_static_catalog_explicitly_round_trips_every_model_spec_execution_field() -> None:
    payload = json.loads(model_registry._CODE_CATALOG_PATH.read_text(encoding="utf-8"))
    expected_fields = {item.name for item in fields(ModelSpec)}

    for model_id, entry in payload["models"].items():
        raw_spec = entry["spec"]
        assert set(raw_spec) == expected_fields, model_id
        loaded_spec = model_registry.get_code_model_spec(model_id)
        for field_name, raw_value in raw_spec.items():
            _assert_json_field_survives_model_spec(field_name, raw_value, getattr(loaded_spec, field_name))


@pytest.mark.parametrize(
    ("mutation", "error"),
    [
        (lambda spec: spec.pop("default_temperature"), "missing ModelSpec fields: default_temperature"),
        (lambda spec: spec.__setitem__("default_temperature", 99), "temperature bounds must contain"),
        (lambda spec: spec["supported_sampling_params"].append(7), "supported_sampling_params.*string list"),
        (lambda spec: spec["reasoning"].pop("supports_enabled"), "every reasoning capability field"),
        (lambda spec: spec.__setitem__("supports_tools", "yes"), "supports_tools.*boolean or null"),
        (
            lambda spec: spec.__setitem__("supports_json_object_response_format", "yes"),
            "supports_json_object_response_format.*boolean",
        ),
        (lambda spec: spec.__setitem__("top_p_max", True), "top_p_max.*number or null"),
        (lambda spec: spec.__setitem__("thinking_mechanism", "magic"), "thinking_mechanism.*budget, adaptive"),
        (lambda spec: spec.__setitem__("supported_text_verbosity", ["extreme"]), "unsupported values"),
        (lambda spec: spec["cost_per_1k_tokens"].pop("cached"), "cost_per_1k_tokens.*exactly"),
        (lambda spec: spec["cost_per_1k_tokens"].__setitem__("discount", "0.1"), "cost_per_1k_tokens.*exactly"),
        (lambda spec: spec["cost_per_1k_tokens"].__setitem__("input", None), "cost_per_1k_tokens.*input.*non-null"),
        (lambda spec: spec["cost_per_1k_tokens"].__setitem__("cached", "NaN"), "cost_per_1k_tokens.*cached"),
        (lambda spec: spec.__setitem__("context_window", -1), "context_window.*positive integer"),
        (
            lambda spec: spec.__setitem__("long_context_token_threshold", 0),
            "long_context_token_threshold.*positive integer",
        ),
        (lambda spec: spec.__setitem__("max_tokens", -1), "max_tokens.*positive integer"),
        (lambda spec: spec.__setitem__("name", 123), "name.*non-empty.*string"),
        (lambda spec: spec.__setitem__("provider", " openai"), "provider.*non-empty trimmed string"),
        (lambda spec: spec.__setitem__("description", 123), "description.*string"),
        (lambda spec: spec.__setitem__("catalog_source", 123), "catalog_source.*string or null"),
        (lambda spec: spec.__setitem__("released_at", 123), "released_at.*ISO date"),
        (lambda spec: spec.__setitem__("released_at", "2026-02-30"), "released_at.*ISO date"),
        (
            lambda spec: spec.__setitem__(
                "long_context_cost_per_1k_tokens",
                {"input": "0.1", "output": "0.2", "cached": None},
            ),
            "long_context_cost_per_1k_tokens.*exactly",
        ),
        (
            lambda spec: spec.__setitem__(
                "service_tier_cost_per_1k_tokens",
                {"batch": {"input": "0.1", "output": None, "cached": None, "cache_write": None}},
            ),
            "service_tier_cost_per_1k_tokens.*batch.*output.*non-null",
        ),
        (
            lambda spec: spec.__setitem__(
                "long_context_service_tier_cost_per_1k_tokens",
                {" batch": {"input": "0.1", "output": "0.2", "cached": None, "cache_write": None}},
            ),
            "long_context_service_tier_cost_per_1k_tokens.*tier names",
        ),
        (
            lambda spec: spec.__setitem__(
                "long_context_service_tier_cost_per_1k_tokens",
                {"priority": {"input": "0.1", "output": "0.2", "cached": None}},
            ),
            "long_context_service_tier_cost_per_1k_tokens.priority.*exactly",
        ),
    ],
)
def test_static_catalog_fails_closed_for_missing_or_malformed_execution_metadata(
    tmp_path: Path,
    mutation,
    error: str,
) -> None:
    payload = json.loads(model_registry._CODE_CATALOG_PATH.read_text(encoding="utf-8"))
    spec = payload["models"][DEFAULT_AGENT_LLM_MODEL]["spec"]
    mutation(spec)
    payload["content_sha256"] = sha256(
        json.dumps(payload["models"], sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    invalid_path = tmp_path / "models.json"
    invalid_path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(RuntimeError, match=error):
        model_registry._load_static_code_catalog(invalid_path)


def test_static_catalog_digest_changes_with_a_financial_fact(tmp_path: Path) -> None:
    payload = json.loads(model_registry._CODE_CATALOG_PATH.read_text(encoding="utf-8"))
    payload["models"][DEFAULT_AGENT_LLM_MODEL]["spec"]["cost_per_1k_tokens"]["input"] = "999"
    payload["content_sha256"] = sha256(
        json.dumps(payload["models"], sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    changed_path = tmp_path / "models.json"
    changed_path.write_text(json.dumps(payload), encoding="utf-8")

    _specs, _metadata, changed_digest = model_registry._load_static_code_catalog(changed_path)

    assert changed_digest != model_registry.get_code_catalog_digest()


def test_static_catalog_rejects_incomplete_required_pricing(tmp_path: Path) -> None:
    payload = json.loads(model_registry._CODE_CATALOG_PATH.read_text(encoding="utf-8"))
    del payload["models"][DEFAULT_AGENT_LLM_MODEL]["spec"]["cost_per_1k_tokens"]["input"]
    payload["content_sha256"] = sha256(
        json.dumps(payload["models"], sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    invalid_path = tmp_path / "models.json"
    invalid_path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(RuntimeError, match="incomplete required pricing"):
        model_registry._load_static_code_catalog(invalid_path)


def test_static_replacement_targets_do_not_depend_on_live_catalog_membership(monkeypatch) -> None:
    source_id = "openai/gpt-5.5"
    replacement_id = "openai/gpt-5.5-pro"
    monkeypatch.setattr(model_registry, "_platform_model_replacements", lambda: {source_id: replacement_id})
    set_catalog_model_specs(
        overrides={},
        discovered={},
        available_model_ids={source_id},
        snapshot_id="catalog:test",
    )
    assert replacement_id in get_agentflow_model_catalog_ids()


def test_reasoning_capable_models_support_the_declared_default_effort() -> None:
    for model_id in get_supported_model_ids():
        spec = get_model_spec(model_id)
        assert spec is not None
        if spec.reasoning is not None and spec.reasoning.state in {"supported", "mandatory"}:
            default_effort = get_default_reasoning_effort(model_id)
            if spec.reasoning.effort_support == "allowlist":
                assert default_effort in spec.reasoning.supported_efforts, model_id
        else:
            assert get_default_reasoning_effort(model_id) is None


def test_gpt_55_pro_rejects_unsupported_lower_reasoning_effort() -> None:
    assert get_default_reasoning_effort("openai/gpt-5.5-pro") == "medium"
    spec = get_model_spec("openai/gpt-5.5-pro")
    with pytest.raises(ReasoningNotSupportedError, match="reasoning effort 'low' is not supported"):
        resolve_reasoning(ReasoningConfig.from_legacy("low"), spec)
    with pytest.raises(ReasoningNotSupportedError, match="cannot be disabled"):
        resolve_reasoning(ReasoningConfig.from_legacy("none"), spec)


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
    assert map_text_verbosity_for_model("high", "anthropic/claude-sonnet-4-20250514") is None

    with pytest.raises(ValueError, match="verbosity='LOW' is invalid"):
        map_text_verbosity_for_model("LOW", "openai/gpt-5.4-mini")

    with pytest.raises(ValueError, match="verbosity='max' is invalid"):
        map_text_verbosity_for_model("max", "openai/gpt-5.4-mini")


def test_unknown_reasoning_effort_is_rejected_at_the_config_boundary() -> None:
    with pytest.raises(ValueError, match="reasoning_effort must be one of"):
        ReasoningConfig.from_legacy("turbo")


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
    assert "gemini/gemini-2.5-flash" in supported
    assert "google/gemini-2.5-flash" not in supported
    assert get_model_provider("gemini/gemini-2.5-flash") == "google"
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
    assert _legacy_effort(grok_43, "none") is None
    assert _legacy_effort(grok_43, "high") == "high"

    grok_multi_agent = get_model_spec("xai/grok-4.20-multi-agent")
    assert grok_multi_agent is not None
    assert grok_multi_agent.context_window == 2_000_000
    assert _legacy_effort(grok_multi_agent, "xhigh") == "xhigh"
    assert _legacy_effort(get_model_spec("xai/grok-4.20-multi-agent-0309"), "xhigh") == "xhigh"

    for built_in_reasoning in ("xai/grok-4.20", "xai/grok-4.20-0309-reasoning"):
        spec = get_model_spec(built_in_reasoning)
        assert spec is not None
        assert model_registry.request_reasoning_efforts(spec.reasoning) is None
        with pytest.raises(ReasoningNotSupportedError, match="does not expose an effort selector"):
            resolve_reasoning(ReasoningConfig.from_legacy("low"), spec)

    for non_reasoning in ("xai/grok-4.20-non-reasoning", "xai/grok-4.20-0309-non-reasoning"):
        with pytest.raises(ReasoningNotSupportedError, match="cannot prove support"):
            resolve_reasoning(ReasoningConfig.from_legacy("high"), get_model_spec(non_reasoning))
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
    assert _legacy_effort(get_model_spec("anthropic/claude-sonnet-4-5-20250929"), "medium") == "medium"
    assert _legacy_effort(get_model_spec("bedrock/anthropic.claude-sonnet-4-20250514-v1:0"), "high") == "high"
    assert _legacy_effort(get_model_spec("anthropic/claude-opus-4-8"), "medium") == "medium"
    assert _legacy_effort(get_model_spec("anthropic/claude-opus-4-8"), "xhigh") == "xhigh"
    assert _legacy_effort(get_model_spec("gemini/gemini-3.5-flash"), "none") is None
    assert _legacy_effort(get_model_spec("gemini/gemini-3.5-flash"), "low") == "low"
    with pytest.raises(ReasoningNotSupportedError, match="reasoning effort 'xhigh' is not supported"):
        resolve_reasoning(ReasoningConfig.from_legacy("xhigh"), get_model_spec("gemini/gemini-3.5-flash"))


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
        model_id for model_id in get_supported_model_ids_for_display() if get_model_provider(model_id) == "anthropic"
    ]

    assert anthropic_models == [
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
        "anthropic/claude-opus-4-1-20250805",
        "anthropic/claude-opus-4-20250522",
        "anthropic/claude-sonnet-4-20250514",
    ]


def test_display_model_ids_sort_grok_families_newest_first() -> None:
    xai_models = [
        model_id for model_id in get_supported_model_ids_for_display() if get_model_provider(model_id) == "xai"
    ]

    assert xai_models.index("xai/grok-4.3") < xai_models.index("xai/grok-4.20")
    assert xai_models.index("xai/grok-4.20") < xai_models.index("xai/grok-4.20-0309-reasoning")
    assert xai_models.index("xai/grok-4.20-0309-reasoning") < xai_models.index("xai/grok-4-1-fast-reasoning")
    assert xai_models.index("xai/grok-4-1-fast-reasoning") < xai_models.index("xai/grok-4")
    assert xai_models.index("xai/grok-4") < xai_models.index("xai/grok-3")
    assert xai_models.index("xai/grok-3") < xai_models.index("xai/grok-3-mini")


def test_old_google_gemini_model_ids_are_not_supported() -> None:
    assert is_supported_model("google/gemini-2.5-flash") is False
    assert get_model_spec("google/gemini-2.5-flash") is None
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


def test_discovered_catalog_models_reject_internal_whitespace() -> None:
    with pytest.raises(ValueError, match="exact provider-qualified ids"):
        set_catalog_model_specs(
            overrides={},
            discovered={
                "openrouter/not curated/model": ModelSpec(
                    provider="openrouter",
                    name="Bad catalog model",
                    context_window=128000,
                    max_tokens=4096,
                    cost_per_1k_tokens={"input": 0.001, "output": 0.001},
                    supported_sampling_params=frozenset(),
                    released_at="2026-07-04",
                    catalog_source="openrouter",
                )
            },
            snapshot_id="catalog:test",
        )


def test_build_llm_config_validates_model_ids() -> None:
    assert build_llm_config({"model": "openai/gpt-5.4-mini", "temperature": 0.7, "max_tokens": None}) == {
        "model": "openai/gpt-5.4-mini",
        "temperature": 0.7,
    }

    with pytest.raises(ValueError, match="leading or trailing whitespace"):
        build_llm_config({"model": " openai/gpt-5.4-mini "})

    with pytest.raises(ValueError, match="Unsupported llm_config.model 'null'"):
        build_llm_config({"model": "null"})

    with pytest.raises(ValueError, match="llm_config.model is required"):
        build_llm_config({"model": None})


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
            "reasoning_effort": "high",
            "top_p": 0.9,
            "frequency_penalty": -0.25,
            "presence_penalty": 1,
        }
    ) == {
        "reasoning_effort": "high",
        "top_p": 0.9,
        "frequency_penalty": -0.25,
        "presence_penalty": 1,
    }

    invalid_configs = [
        ({"unknown": True}, "unsupported keys"),
        ({"reasoning_effort": "turbo"}, "reasoning_effort must be one of"),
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
        "bedrock/anthropic.claude-sonnet-4-20250514-v1:0",
        "gemini/gemini-2.5-flash",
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
        "framework.llm.model_registry.supports_json_schema_response_format",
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
    with pytest.raises(ValueError, match="llm_config.model is required"):
        apply_llm_config_update(existing, {"model": None})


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


def test_catalog_model_specs_reject_malformed_provider_prefix() -> None:
    with pytest.raises(ValueError, match="provider-qualified ids"):
        set_catalog_model_specs(
            overrides={},
            discovered={
                "/model": ModelSpec(
                    "Bad Model",
                    1024,
                    "openrouter",
                    cost_per_1k_tokens={"input": 0.001, "output": 0.001, "cached": 0.001, "cache_write": 0.001},
                    supported_sampling_params=frozenset(),
                    released_at="2026-07-04",
                    catalog_source="test",
                )
            },
            snapshot_id="test:bad",
        )


@pytest.mark.parametrize("model", ["openai/gpt-image-1.5", "gemini/gemini-3.1-flash-image"])
def test_image_models_are_not_accepted_as_agent_chat_models(model):
    with pytest.raises(ValueError, match="must be a chat model"):
        model_registry.build_llm_config({"model": model})
