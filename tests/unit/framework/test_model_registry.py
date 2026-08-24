from __future__ import annotations

from datetime import date
from decimal import Decimal
import importlib.util
from pathlib import Path

from pydantic import BaseModel, ValidationError
import pytest

from config.settings import DEFAULT_AGENT_LLM_MODEL, DEFAULT_TOOL_LLM_MODEL
import framework.llm.model_registry as model_registry
from framework.llm.model_registry import (
    LLMGenerationConfig,
    ModelSpec,
    SupportedModelId,
    apply_llm_config_update,
    build_llm_config,
    clear_spec_overrides,
    get_agentflow_model_catalog_ids,
    get_canonical_model_id,
    get_default_reasoning_effort,
    get_model_provider,
    get_model_spec,
    get_published_batch_rates,
    get_supported_model_ids,
    get_supported_model_ids_for_display,
    is_supported_model,
    map_reasoning_effort_for_model,
    map_text_verbosity_for_model,
    normalize_supported_model_id,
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


def test_code_owned_models_have_an_explicit_sampling_capability_state() -> None:
    expected_without_sampling = {
        "anthropic/claude-fable-5",
        "anthropic/claude-mythos-5",
        "anthropic/claude-opus-5",
        "anthropic/claude-opus-4-7",
        "anthropic/claude-opus-4-8",
        "anthropic/claude-sonnet-5",
        "openrouter/anthropic/claude-opus-4.8",
    }
    actual_without_sampling = {
        model_id for model_id, spec in model_registry._CANONICAL_REGISTRY.items() if not spec.supported_sampling_params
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
    assert spec.supported_reasoning_efforts == ["none", "low", "medium", "high", "xhigh"]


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


def test_agentflow_catalog_fails_closed_until_live_catalog_is_ready() -> None:
    set_model_catalog_ready(False)
    try:
        assert get_agentflow_model_catalog_ids() == []
    finally:
        clear_spec_overrides()


def test_catalog_gate_defaults_closed_in_a_fresh_process() -> None:
    """Only the ASGI lifespan and the catalog service may open the gate."""
    module_spec = importlib.util.spec_from_file_location(
        "model_registry_fresh_default",
        Path(model_registry.__file__),
    )
    assert module_spec is not None and module_spec.loader is not None
    fresh = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(fresh)

    assert fresh._CATALOG_READY is False
    assert fresh.get_agentflow_model_catalog_ids() == []
    assert fresh.get_model_access_catalog_ids() == []
    assert fresh.is_model_currently_available(DEFAULT_AGENT_LLM_MODEL) is False
    assert fresh.is_catalog_model(DEFAULT_AGENT_LLM_MODEL) is False

    # Clearing the overlay must also close the gate, never re-open it.
    fresh.set_model_catalog_ready(True)
    fresh.clear_spec_overrides()
    assert fresh._CATALOG_READY is False


def test_agentflow_catalog_drops_replacement_targets_missing_from_live_catalog(monkeypatch) -> None:
    source_id = "openai/gpt-5.5"
    replacement_id = "openai/gpt-5.5-pro"
    monkeypatch.setattr(model_registry, "_platform_model_replacements", lambda: {source_id: replacement_id})
    set_catalog_model_specs(
        overrides={},
        discovered={},
        available_model_ids={source_id},
        snapshot_id="catalog:test",
    )
    assert get_agentflow_model_catalog_ids() == []


def test_reasoning_capable_models_support_the_declared_default_effort() -> None:
    for model_id in get_supported_model_ids():
        spec = get_model_spec(model_id)
        assert spec is not None
        if spec.supported_reasoning_efforts is not None:
            default_effort = get_default_reasoning_effort(model_id)
            assert default_effort in spec.supported_reasoning_efforts, model_id
        else:
            assert get_default_reasoning_effort(model_id) is None


def test_gpt_55_pro_clamps_low_reasoning_effort_to_medium() -> None:
    assert get_default_reasoning_effort("openai/gpt-5.5-pro") == "medium"
    assert map_reasoning_effort_for_model("low", "openai/gpt-5.5-pro") == "medium"
    assert map_reasoning_effort_for_model("none", "openai/gpt-5.5-pro") == "medium"


def test_discovered_reasoning_model_rejects_missing_default_effort() -> None:
    try:
        set_catalog_model_specs(
            overrides={},
            discovered={
                "openrouter/reasoning-without-default": ModelSpec(
                    provider="openrouter",
                    name="Invalid reasoning model",
                    context_window=128000,
                    supported_reasoning_efforts=[],
                    supports_tools=True,
                    supported_sampling_params=frozenset(),
                    released_at="2026-07-16",
                    catalog_source="test",
                )
            },
            snapshot_id="test:missing-default-reasoning-effort",
        )
        pytest.fail("expected empty supported_reasoning_efforts to fail validation")
    except ValueError as exc:
        assert "must declare at least one supported reasoning effort" in str(exc)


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


def test_unknown_reasoning_effort_is_not_mapped_for_supported_models() -> None:
    with pytest.raises(ValueError, match="reasoning_effort='turbo' is not supported"):
        map_reasoning_effort_for_model("turbo", "openai/gpt-5.4-mini")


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
    assert map_reasoning_effort_for_model("none", "xai/grok-4.3") == "none"
    assert map_reasoning_effort_for_model("high", "xai/grok-4.3") == "high"

    grok_multi_agent = get_model_spec("xai/grok-4.20-multi-agent")
    assert grok_multi_agent is not None
    assert grok_multi_agent.context_window == 2_000_000
    assert map_reasoning_effort_for_model("xhigh", "xai/grok-4.20-multi-agent") == "xhigh"
    assert map_reasoning_effort_for_model("xhigh", "xai/grok-4.20-multi-agent-0309") == "xhigh"

    assert map_reasoning_effort_for_model("high", "xai/grok-4.20-non-reasoning") is None
    assert map_reasoning_effort_for_model("high", "xai/grok-4.20-0309-non-reasoning") is None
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


def test_anthropic_and_gemini_reasoning_effort_maps_for_declared_models() -> None:
    assert map_reasoning_effort_for_model("medium", "anthropic/claude-sonnet-4-5-20250929") == "medium"
    assert map_reasoning_effort_for_model("high", "bedrock/anthropic.claude-sonnet-4-20250514-v1:0") == "high"
    assert map_reasoning_effort_for_model("medium", "anthropic/claude-opus-4-8") == "medium"
    assert map_reasoning_effort_for_model("xhigh", "anthropic/claude-opus-4-8") == "xhigh"
    assert map_reasoning_effort_for_model("none", "gemini/gemini-3.5-flash") == "none"
    assert map_reasoning_effort_for_model("low", "gemini/gemini-3.5-flash") == "low"
    with pytest.raises(ValueError, match="reasoning_effort='xhigh' is not supported"):
        map_reasoning_effort_for_model("xhigh", "gemini/gemini-3.5-flash")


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
    assert spec.supported_reasoning_efforts is None
    assert supports_json_schema_response_format("openrouter/openai/gpt-5.4-nano") is True
    assert get_model_provider("openrouter/openai/gpt-5.4-nano") == "openrouter"
    assert get_canonical_model_id("openrouter/openai/gpt-5.4-nano") == "openrouter/openai/gpt-5.4-nano"
    assert get_canonical_model_id("openai/gpt-5.4-nano") == "openai/gpt-5.4-nano"


def test_display_model_ids_sort_anthropic_newest_first() -> None:
    anthropic_models = [
        model_id for model_id in get_supported_model_ids_for_display() if get_model_provider(model_id) == "anthropic"
    ]

    assert anthropic_models == [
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
