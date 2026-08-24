"""Unit tests for the refreshable model-catalog overlay.

Fixture data is real: the LiteLLM map excerpt is copied verbatim from the
installed ``litellm`` package's pricing map for allowlisted models, and the
xAI / models.dev fixtures follow those APIs' documented response shapes with
the providers' real published prices. No live network.
"""

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

import httpx
import pytest

from config import settings as config_settings
from framework.billing.pricing import compute_cost
import framework.llm.model_catalog as model_catalog
from framework.llm.model_catalog import (
    CatalogSnapshot,
    ModelCatalogDisabledError,
    ModelCatalogRefreshError,
    ModelCatalogService,
)
from framework.llm.model_registry import (
    SupportedModelId,
    clear_spec_overrides,
    get_active_catalog_snapshot_id,
    get_agentflow_model_catalog_ids,
    get_canonical_model_id,
    get_catalog_model_ids,
    get_code_model_spec,
    get_known_model_ids,
    get_model_spec,
    get_supported_model_ids,
    is_agentflow_model_catalog_id,
    is_supported_model,
    normalize_supported_model_id,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.mock_only]

_FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "model_catalog"

_LITELLM_MAP = json.loads((_FIXTURES / "litellm_map_excerpt.json").read_text())
_XAI_MODELS = json.loads((_FIXTURES / "xai_language_models.json").read_text())["models"]
_MODELS_DEV = json.loads((_FIXTURES / "models_dev_excerpt.json").read_text())
_OPENROUTER_MODELS = {
    "openai/gpt-5.4-nano": {
        "id": "openai/gpt-5.4-nano",
        "pricing": {
            "prompt": "0.0000002",
            "completion": "0.00000125",
            "input_cache_read": "0.00000002",
        },
        "context_length": 400000,
        "supported_parameters": ["top_p"],
        "top_provider": {"max_completion_tokens": 128000},
    },
    "not-curated/model": {
        "id": "not-curated/model",
        "name": "Not Curated Model",
        "pricing": {"prompt": "0.0000001", "completion": "0.0000002"},
        "context_length": 12345,
        "architecture": {"input_modalities": ["text", "image"], "output_modalities": ["text"]},
        "supported_parameters": ["tools", "structured_outputs", "verbosity"],
        "top_provider": {"max_completion_tokens": 6789},
    },
    "positive/model": {
        "id": "positive/model",
        "name": "Positive Capability Model",
        "pricing": {"prompt": "0.0000001", "completion": "0.0000002", "input_cache_write": "0"},
        "context_length": 12345,
        "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]},
        "supported_parameters": ["tools", "top_p"],
        "top_provider": {"max_completion_tokens": 6789},
    },
}


@pytest.fixture(autouse=True)
def _clean_overrides(monkeypatch, tmp_path):
    """Catalog overrides are module-global; never leak them into other test files."""
    monkeypatch.setattr(config_settings, "MODEL_CATALOG_SNAPSHOT_PATH", str(tmp_path / "model_catalog_snapshot.json"))
    clear_spec_overrides()
    yield
    clear_spec_overrides()


def _patch_sources(
    monkeypatch,
    *,
    raw_map: dict | None = None,
    ref: str = "abc123def456",
    xai: list | None = None,
    openrouter: dict[str, dict] | None = None,
    models_dev: dict | None = None,
    min_entries: int = 1,
    min_coverage: float = 0.0,
) -> None:
    """Point the catalog at fixture data and relax snapshot-size thresholds.

    The fixture map intentionally stays a real excerpt (9 entries covering
    9/29 allowlisted models), so accept-path tests lower the thresholds and
    the snapshot-rejection tests keep the production defaults.
    """
    effective_map = dict(_LITELLM_MAP) if raw_map is None else raw_map

    async def fake_litellm(client):
        return effective_map, ref

    async def fake_xai(client):
        return xai

    async def fake_openrouter(client):
        return openrouter

    async def fake_models_dev(client):
        return models_dev

    monkeypatch.setattr(model_catalog, "_fetch_litellm_map", fake_litellm)
    monkeypatch.setattr(model_catalog, "_fetch_xai_models", fake_xai)
    monkeypatch.setattr(model_catalog, "_fetch_openrouter_models", fake_openrouter)
    monkeypatch.setattr(model_catalog, "_fetch_models_dev", fake_models_dev)
    monkeypatch.setattr(model_catalog, "_MIN_LITELLM_MAP_ENTRIES", min_entries)
    monkeypatch.setattr(model_catalog, "_MIN_PRICED_MODEL_COVERAGE", min_coverage)


def _refresh(service: ModelCatalogService) -> CatalogSnapshot:
    return asyncio.run(service.refresh())


# ---------------------------------------------------------------------------
# Normalization
# ---------------------------------------------------------------------------


def test_litellm_per_token_rates_normalize_to_per_1k():
    facts = model_catalog._litellm_facts("openai/gpt-5.5", get_code_model_spec("openai/gpt-5.5"), _LITELLM_MAP)
    assert facts is not None
    rates = facts.cost_per_1k_tokens
    assert rates["input"] == pytest.approx(0.005)
    assert rates["output"] == pytest.approx(0.03)
    assert rates["cached"] == pytest.approx(0.0005)
    # OpenAI publishes no cache-creation rate for this model; do not invent one.
    assert rates["cache_write"] is None
    assert facts.context_window == 1050000
    assert facts.max_tokens == 128000


def test_litellm_deprecation_date_removes_sunset_model_from_agentflow_catalog(monkeypatch):
    raw_map = dict(_LITELLM_MAP)
    raw_map["claude-sonnet-4-20250514"] = {
        "litellm_provider": "anthropic",
        "mode": "chat",
        "input_cost_per_token": 0.000003,
        "output_cost_per_token": 0.000015,
        "max_input_tokens": 200000,
        "max_output_tokens": 8192,
        "supports_function_calling": True,
        "deprecation_date": "2026-06-15",
    }
    raw_map["claude-sonnet-4"] = {
        key: value for key, value in raw_map["claude-sonnet-4-20250514"].items() if key != "deprecation_date"
    }
    _patch_sources(monkeypatch, raw_map=raw_map)

    snapshot = _refresh(ModelCatalogService())

    model_id = "anthropic/claude-sonnet-4-20250514"
    assert model_id not in snapshot.available_model_ids
    assert "anthropic/claude-sonnet-4" not in snapshot.available_model_ids
    assert model_id not in get_agentflow_model_catalog_ids()
    assert "anthropic/claude-sonnet-4" not in get_agentflow_model_catalog_ids()
    assert is_agentflow_model_catalog_id(model_id) is False
    payload = json.loads(Path(config_settings.MODEL_CATALOG_SNAPSHOT_PATH).read_text(encoding="utf-8"))
    assert model_id not in payload["snapshot"]["available_model_ids"]

    clear_spec_overrides()
    restored = ModelCatalogService()
    assert restored.load_persisted_snapshot() is True
    assert model_id not in get_agentflow_model_catalog_ids()


def test_litellm_deprecated_entries_outside_runtime_catalog_do_not_reject_refresh(monkeypatch):
    raw_map = dict(_LITELLM_MAP)
    raw_map["retired-uncatalogued-model"] = {
        **raw_map["gpt-5.5"],
        "litellm_provider": "anthropic",
        "deprecation_date": "2026-06-15",
    }
    raw_map["uncertain-uncatalogued-model"] = {
        **raw_map["gpt-5.5"],
        "litellm_provider": "anthropic",
        "deprecation_date": "not-a-date",
    }
    _patch_sources(monkeypatch, raw_map=raw_map)

    snapshot = _refresh(ModelCatalogService())

    model_id = "anthropic/retired-uncatalogued-model"
    assert model_id not in snapshot.available_model_ids
    assert model_id not in snapshot.discovered
    assert model_id not in get_agentflow_model_catalog_ids()
    uncertain_id = "anthropic/uncertain-uncatalogued-model"
    assert uncertain_id not in snapshot.available_model_ids
    assert uncertain_id not in snapshot.discovered


def test_litellm_tier_threshold_parsed_from_above_keys():
    facts = model_catalog._litellm_facts("openai/gpt-5.5", get_code_model_spec("openai/gpt-5.5"), _LITELLM_MAP)
    assert facts is not None
    assert facts.long_context_token_threshold == 272000
    tier = facts.long_context_cost_per_1k_tokens
    assert tier["input"] == pytest.approx(0.01)
    assert tier["output"] == pytest.approx(0.045)
    assert tier["cached"] == pytest.approx(0.001)
    assert tier["cache_write"] is None


def test_litellm_service_tier_rates_are_parsed_from_map_keys():
    facts = model_catalog._litellm_facts(
        "openai/gpt-5.4-mini", get_code_model_spec("openai/gpt-5.4-mini"), _LITELLM_MAP
    )
    assert facts is not None
    service_tiers = facts.service_tier_cost_per_1k_tokens
    assert service_tiers is not None
    assert service_tiers["batch"]["input"] == pytest.approx(0.000375)
    assert service_tiers["batch"]["cached"] == pytest.approx(0.0000375)
    assert service_tiers["flex"]["output"] == pytest.approx(0.00225)
    assert service_tiers["priority"]["input"] == pytest.approx(0.0015)
    assert service_tiers["priority"]["output"] == pytest.approx(0.009)


def test_service_tier_cached_rate_preserves_base_rate_when_missing():
    spec = get_code_model_spec("openai/gpt-5.5")
    entry = {
        "input_cost_per_token": 0.000005,
        "output_cost_per_token": 0.00003,
        "cache_read_input_token_cost": 0.0000005,
        "input_cost_per_token_batches": 0.0000025,
        "output_cost_per_token_batches": 0.000015,
    }
    facts = model_catalog._litellm_facts("openai/gpt-5.5", spec, {"gpt-5.5": entry})

    assert facts is not None
    assert facts.service_tier_cost_per_1k_tokens is not None
    assert facts.service_tier_cost_per_1k_tokens["batch"]["input"] == pytest.approx(0.0025)
    assert facts.service_tier_cost_per_1k_tokens["batch"]["cached"] == pytest.approx(0.0005)


def test_litellm_long_context_service_tier_rates_are_parsed_when_published():
    facts = model_catalog._litellm_facts(
        "gemini/gemini-2.5-pro", get_code_model_spec("gemini/gemini-2.5-pro"), _LITELLM_MAP
    )
    assert facts is not None
    long_service_tiers = facts.long_context_service_tier_cost_per_1k_tokens
    assert long_service_tiers is not None
    assert long_service_tiers["priority"]["input"] == pytest.approx(0.0025)
    assert long_service_tiers["priority"]["output"] == pytest.approx(0.015)


def test_long_context_service_tier_cached_rate_preserves_base_rate_when_missing():
    spec = get_code_model_spec("openai/gpt-5.5")
    entry = {
        "input_cost_per_token": 0.000005,
        "output_cost_per_token": 0.00003,
        "cache_read_input_token_cost": 0.0000005,
        "input_cost_per_token_above_272k_tokens": 0.00001,
        "output_cost_per_token_above_272k_tokens": 0.000045,
        "cache_read_input_token_cost_above_272k_tokens": 0.000001,
        "input_cost_per_token_above_272k_tokens_batches": 0.000005,
        "output_cost_per_token_above_272k_tokens_batches": 0.0000225,
    }
    facts = model_catalog._litellm_facts("openai/gpt-5.5", spec, {"gpt-5.5": entry})

    assert facts is not None
    assert facts.long_context_service_tier_cost_per_1k_tokens is not None
    assert facts.long_context_service_tier_cost_per_1k_tokens["batch"]["input"] == pytest.approx(0.005)
    assert facts.long_context_service_tier_cost_per_1k_tokens["batch"]["cached"] == pytest.approx(0.001)


def test_tier_regex_parses_gemini_200k_threshold():
    tier = model_catalog._parse_litellm_tier(_LITELLM_MAP["gemini/gemini-2.5-pro"])
    assert tier is not None
    assert tier.threshold_tokens == 200000
    assert tier.input == pytest.approx(0.0025)
    assert tier.output == pytest.approx(0.015)
    assert tier.cached == pytest.approx(0.00025)
    assert tier.cache_write is None


def test_anthropic_cache_write_comes_from_map_not_input_rate():
    spec = get_code_model_spec("anthropic/claude-sonnet-4-5-20250929")
    facts = model_catalog._litellm_facts("anthropic/claude-sonnet-4-5-20250929", spec, _LITELLM_MAP)
    assert facts is not None
    assert facts.cost_per_1k_tokens["cache_write"] == pytest.approx(0.00375)
    assert facts.long_context_cost_per_1k_tokens["cache_write"] == pytest.approx(0.0075)


def test_missing_input_or_output_rate_means_not_covered():
    entry = dict(_LITELLM_MAP["xai/grok-3"])
    del entry["output_cost_per_token"]
    spec = get_code_model_spec("xai/grok-3")
    assert model_catalog._litellm_facts("xai/grok-3", spec, {"xai/grok-3": entry}) is None


def test_missing_cached_rate_falls_back_to_code_value():
    entry = dict(_LITELLM_MAP["xai/grok-3"])
    del entry["cache_read_input_token_cost"]
    spec = get_code_model_spec("xai/grok-3")
    facts = model_catalog._litellm_facts("xai/grok-3", spec, {"xai/grok-3": entry})
    assert facts is not None
    assert facts.cost_per_1k_tokens["cached"] == spec.cost_per_1k_tokens["cached"]


def test_missing_anthropic_cache_write_keeps_code_value():
    entry = dict(_LITELLM_MAP["claude-sonnet-4-5-20250929"])
    del entry["cache_creation_input_token_cost"]
    spec = get_code_model_spec("anthropic/claude-sonnet-4-5-20250929")
    facts = model_catalog._litellm_facts(
        "anthropic/claude-sonnet-4-5-20250929", spec, {"claude-sonnet-4-5-20250929": entry}
    )
    assert facts is not None
    assert facts.cost_per_1k_tokens["cache_write"] == spec.cost_per_1k_tokens["cache_write"]
    assert facts.cost_per_1k_tokens["cache_write"] != facts.cost_per_1k_tokens["input"]


def test_xai_cents_per_100m_tokens_convert_to_per_1k():
    # grok-3 prompt price 30000 (cents per 100M tokens) == $0.003 per 1k.
    assert model_catalog._xai_per_1k(30000) == pytest.approx(0.003)
    assert model_catalog._xai_per_1k(150000) == pytest.approx(0.015)
    assert model_catalog._xai_per_1k("30000") is None


def test_rate_conversions_reject_non_finite_values():
    assert model_catalog._per_1k(float("inf")) is None
    assert model_catalog._per_1k(float("nan")) is None
    assert model_catalog._xai_per_1k(float("inf")) is None
    assert model_catalog._xai_per_1k(float("nan")) is None
    assert model_catalog._decimal_per_1k("Infinity") is None
    assert model_catalog._decimal_per_1k("NaN") is None


def test_positive_int_rejects_boolean_and_fractional_token_limits():
    assert model_catalog._positive_int(128000) == 128000
    assert model_catalog._positive_int(128000.0) == 128000
    assert model_catalog._positive_int(128000.5) is None
    assert model_catalog._positive_int(True) is None
    assert model_catalog._positive_int("128000") is None


def test_openrouter_string_rates_normalize_to_per_1k():
    facts = model_catalog._openrouter_facts(
        "openrouter/openai/gpt-5.4-nano",
        get_code_model_spec("openrouter/openai/gpt-5.4-nano"),
        _OPENROUTER_MODELS,
    )

    assert facts is not None
    assert facts.cost_per_1k_tokens == {
        "input": pytest.approx(0.0002),
        "output": pytest.approx(0.00125),
        "cached": pytest.approx(0.00002),
        "cache_write": None,
    }
    assert facts.context_window == 400000
    assert facts.max_tokens == 128000


def test_openrouter_explicit_zero_cache_write_rate_is_published():
    model = json.loads(json.dumps(_OPENROUTER_MODELS["openai/gpt-5.4-nano"]))
    model["pricing"]["input_cache_write"] = "0"

    facts = model_catalog._openrouter_facts(
        "openrouter/openai/gpt-5.4-nano",
        get_code_model_spec("openrouter/openai/gpt-5.4-nano"),
        {"openai/gpt-5.4-nano": model},
    )

    assert facts is not None
    assert facts.cost_per_1k_tokens["cache_write"] == 0.0


def test_openrouter_bad_string_rates_are_not_covered():
    spec = get_code_model_spec("openrouter/openai/gpt-5.4-nano")
    bad_models = {
        "openai/gpt-5.4-nano": {
            "id": "openai/gpt-5.4-nano",
            "pricing": {"prompt": "free-ish", "completion": "0.00000125"},
            "context_length": 400000,
        }
    }

    assert model_catalog._openrouter_facts("openrouter/openai/gpt-5.4-nano", spec, bad_models) is None


def test_openrouter_non_string_rates_are_not_covered():
    spec = get_code_model_spec("openrouter/openai/gpt-5.4-nano")
    numeric_models = {
        "openai/gpt-5.4-nano": {
            "id": "openai/gpt-5.4-nano",
            "pricing": {"prompt": 0.0000002, "completion": "0.00000125"},
            "context_length": 400000,
        }
    }

    assert model_catalog._openrouter_facts("openrouter/openai/gpt-5.4-nano", spec, numeric_models) is None


def test_openrouter_source_sends_initialized_headers(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")

    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {"data": []}

    class CapturingClient:
        def __init__(self):
            self.headers = None

        async def get(self, _url, *, headers):
            self.headers = headers
            return FakeResponse()

    client = CapturingClient()

    assert asyncio.run(model_catalog._fetch_openrouter_models(client)) == {}
    assert client.headers == {
        "Accept": "application/json",
        "Authorization": "Bearer sk-or-test",
    }


def test_xai_facts_override_litellm_field_by_field():
    spec = get_code_model_spec("xai/grok-3")
    litellm_facts = model_catalog._litellm_facts("xai/grok-3", spec, _LITELLM_MAP)
    entry = model_catalog._find_xai_entry("xai/grok-3", _XAI_MODELS)
    assert entry is not None
    merged = model_catalog._merge_xai_facts(spec, litellm_facts, entry)
    rates = merged.cost_per_1k_tokens
    assert rates["input"] == pytest.approx(0.003)
    assert rates["output"] == pytest.approx(0.015)
    assert rates["cached"] == pytest.approx(0.00075)
    assert rates["cache_write"] is None
    # Token limits stay litellm-sourced — xAI's catalog doesn't carry them.
    assert merged.context_window == litellm_facts.context_window


def test_xai_long_context_tier_applies():
    spec = get_code_model_spec("xai/grok-4-1-fast-reasoning")
    litellm_facts = model_catalog._litellm_facts("xai/grok-4-1-fast-reasoning", spec, _LITELLM_MAP)
    entry = model_catalog._find_xai_entry("xai/grok-4-1-fast-reasoning", _XAI_MODELS)
    merged = model_catalog._merge_xai_facts(spec, litellm_facts, entry)
    assert merged.long_context_token_threshold == 128000
    tier = merged.long_context_cost_per_1k_tokens
    assert tier["input"] == pytest.approx(0.0004)
    assert tier["output"] == pytest.approx(0.001)
    assert tier["cache_write"] is None


def test_xai_entry_matches_via_alias():
    assert model_catalog._find_xai_entry("xai/grok-3-latest", _XAI_MODELS) is _XAI_MODELS[0]


def test_models_dev_rates_resolve_google_provider_alias():
    spec = get_code_model_spec("gemini/gemini-2.5-pro")
    rates = model_catalog._models_dev_rates("gemini/gemini-2.5-pro", spec, _MODELS_DEV)
    assert rates["input"] == pytest.approx(0.00125)
    assert rates["output"] == pytest.approx(0.01)


def test_models_dev_rates_costless_first_key_does_not_abort_second_key():
    # The litellm prefix ("gemini") carries an entry with a non-dict cost while
    # the second provider key ("google") holds the real rates. A cost-less entry
    # under one key must not abandon the cross-check against the other key.
    spec = get_code_model_spec("gemini/gemini-2.5-pro")
    models_dev = json.loads(json.dumps(_MODELS_DEV))
    models_dev["gemini"] = {"models": {"gemini-2.5-pro": {"cost": None}}}
    rates = model_catalog._models_dev_rates("gemini/gemini-2.5-pro", spec, models_dev)
    assert rates["input"] == pytest.approx(0.00125)
    assert rates["output"] == pytest.approx(0.01)


def test_litellm_ref_falls_back_to_etag_when_commit_lookup_fails():
    class _FailingClient:
        async def get(self, *args, **kwargs):
            raise httpx.ConnectError("github unreachable")

    map_response = httpx.Response(200, headers={"ETag": 'W/"deadbeefcafe"'})
    ref = asyncio.run(model_catalog._resolve_litellm_ref(_FailingClient(), map_response))
    assert ref == "deadbeefcafe"

    bare_response = httpx.Response(200)
    fallback = asyncio.run(model_catalog._resolve_litellm_ref(_FailingClient(), bare_response))
    # No ETag either: fetched-at ISO timestamp.
    assert fallback.startswith("20")


# ---------------------------------------------------------------------------
# Snapshot-level validation
# ---------------------------------------------------------------------------


def test_snapshot_rejected_when_map_below_minimum_entries(monkeypatch):
    _patch_sources(monkeypatch, min_entries=model_catalog._MIN_LITELLM_MAP_ENTRIES)
    service = ModelCatalogService()
    with pytest.raises(ModelCatalogRefreshError, match="entries"):
        _refresh(service)
    assert service.active_snapshot_id is None
    assert get_active_catalog_snapshot_id() is None


def test_snapshot_rejected_when_priced_coverage_below_threshold(monkeypatch):
    # The real excerpt covers 9 of 29 priced allowlisted models (~31%) — below
    # the production 80% floor.
    _patch_sources(monkeypatch, min_coverage=model_catalog._MIN_PRICED_MODEL_COVERAGE)
    service = ModelCatalogService()
    with pytest.raises(ModelCatalogRefreshError, match="priced allowlisted models"):
        _refresh(service)
    assert get_active_catalog_snapshot_id() is None


def test_failed_refresh_keeps_previous_snapshot_active(monkeypatch):
    _patch_sources(monkeypatch, ref="firstref00001")
    service = ModelCatalogService()
    _refresh(service)
    assert get_active_catalog_snapshot_id() == "litellm:firstref00001"

    async def broken_fetch(client):
        raise httpx.ConnectTimeout("raw.githubusercontent.com timed out")

    monkeypatch.setattr(model_catalog, "_fetch_litellm_map", broken_fetch)
    with pytest.raises(ModelCatalogRefreshError):
        _refresh(service)
    assert service.active_snapshot_id == "litellm:firstref00001"
    assert get_active_catalog_snapshot_id() == "litellm:firstref00001"
    assert get_model_spec("openai/gpt-5.5").max_tokens == 128000
    assert get_agentflow_model_catalog_ids() == []


# ---------------------------------------------------------------------------
# Per-model validation
# ---------------------------------------------------------------------------


def test_rate_change_over_5x_rejects_model_and_keeps_effective_facts(monkeypatch):
    raw_map = {key: dict(entry) for key, entry in _LITELLM_MAP.items()}
    raw_map["gpt-5.5"]["input_cost_per_token"] = raw_map["gpt-5.5"]["input_cost_per_token"] * 10
    _patch_sources(monkeypatch, raw_map=raw_map)
    service = ModelCatalogService()
    snapshot = _refresh(service)

    rejection = next(finding for finding in snapshot.rejected if finding["model"] == "openai/gpt-5.5")
    assert rejection["kind"] == "rate_change_exceeds_bounds"
    assert rejection["field"] == "cost_per_1k_tokens.input"
    # No prior snapshot: the model keeps its code facts.
    code_spec = get_code_model_spec("openai/gpt-5.5")
    assert get_model_spec("openai/gpt-5.5").cost_per_1k_tokens == code_spec.cost_per_1k_tokens
    # Other models still applied.
    assert get_model_spec("openai/gpt-5.4-mini").context_window == 272000


def test_negative_rate_rejects_model(monkeypatch):
    raw_map = {key: dict(entry) for key, entry in _LITELLM_MAP.items()}
    raw_map["xai/grok-3"]["output_cost_per_token"] = -1.5e-05
    _patch_sources(monkeypatch, raw_map=raw_map)
    snapshot = _refresh(ModelCatalogService())
    rejection = next(finding for finding in snapshot.rejected if finding["model"] == "xai/grok-3")
    assert rejection["kind"] == "negative_rate"
    assert get_model_spec("xai/grok-3").cost_per_1k_tokens == get_code_model_spec("xai/grok-3").cost_per_1k_tokens


def test_rate_change_bounds_treat_zero_to_positive_as_unbounded_increase():
    # A currently-free rate jumping to any positive value is the over-billing
    # direction and must be out of bounds; ratios near the 5x factor behave
    # symmetrically in both directions.
    assert model_catalog._rate_change_out_of_bounds(0.0, 0.001) is True
    assert model_catalog._rate_change_out_of_bounds(None, 0.001) is False
    assert model_catalog._rate_change_out_of_bounds(0.003, 0.0) is False
    assert model_catalog._rate_change_out_of_bounds(0.003, 0.016) is True
    assert model_catalog._rate_change_out_of_bounds(0.003, 0.014) is False
    assert model_catalog._rate_change_out_of_bounds(0.016, 0.003) is True


def test_tier_rate_change_over_5x_rejects_model(monkeypatch):
    raw_map = {key: dict(entry) for key, entry in _LITELLM_MAP.items()}
    raw_map["gemini/gemini-2.5-pro"]["input_cost_per_token_above_200k_tokens"] = (
        raw_map["gemini/gemini-2.5-pro"]["input_cost_per_token_above_200k_tokens"] * 10
    )
    _patch_sources(monkeypatch, raw_map=raw_map)
    snapshot = _refresh(ModelCatalogService())
    rejection = next(finding for finding in snapshot.rejected if finding["model"] == "gemini/gemini-2.5-pro")
    assert rejection["kind"] == "rate_change_exceeds_bounds"
    assert rejection["field"] == "long_context_cost_per_1k_tokens.input"
    code_spec = get_code_model_spec("gemini/gemini-2.5-pro")
    assert get_model_spec("gemini/gemini-2.5-pro").long_context_cost_per_1k_tokens == (
        code_spec.long_context_cost_per_1k_tokens
    )


def test_gemini_catalog_ignores_explicit_cache_write_rates():
    raw_map = {key: dict(entry) for key, entry in _LITELLM_MAP.items()}
    entry = raw_map["gemini/gemini-2.5-pro"]
    entry.update(
        {
            "cache_creation_input_token_cost": 1.25e-06,
            "cache_creation_input_token_cost_above_200k_tokens": 2.5e-06,
            "cache_creation_input_token_cost_priority": 1.25e-06,
            "cache_creation_input_token_cost_above_200k_tokens_priority": 2.5e-06,
        }
    )

    facts = model_catalog._litellm_facts(
        "gemini/gemini-2.5-pro",
        get_code_model_spec("gemini/gemini-2.5-pro"),
        raw_map,
    )

    assert facts is not None
    assert facts.cost_per_1k_tokens["cache_write"] is None
    assert facts.long_context_cost_per_1k_tokens["cache_write"] is None
    assert facts.service_tier_cost_per_1k_tokens["priority"]["cache_write"] is None
    assert facts.long_context_service_tier_cost_per_1k_tokens["priority"]["cache_write"] is None


def test_zero_rate_rejects_model_when_code_rate_nonzero(monkeypatch):
    raw_map = {key: dict(entry) for key, entry in _LITELLM_MAP.items()}
    raw_map["claude-opus-4-6"]["input_cost_per_token"] = 0.0
    _patch_sources(monkeypatch, raw_map=raw_map)
    snapshot = _refresh(ModelCatalogService())
    rejection = next(finding for finding in snapshot.rejected if finding["model"] == "anthropic/claude-opus-4-6")
    assert rejection["kind"] == "zero_rate"


def test_missing_dynamic_rate_may_correct_an_active_overlay():
    code_spec = get_code_model_spec("xai/grok-3")
    effective_spec = replace(
        code_spec,
        cost_per_1k_tokens={**code_spec.cost_per_1k_tokens, "cache_write": 0.003},
    )
    facts = model_catalog._merge_xai_facts(code_spec, None, _XAI_MODELS[0])
    assert facts is not None

    assert model_catalog._validate_model_facts("xai/grok-3", effective_spec, facts) is None


def test_zero_service_tier_rate_rejects_model_when_effective_rate_nonzero(monkeypatch):
    raw_map = {key: dict(entry) for key, entry in _LITELLM_MAP.items()}
    raw_map["gpt-5.4-mini"]["input_cost_per_token_priority"] = 0.0
    _patch_sources(monkeypatch, raw_map=raw_map)
    snapshot = _refresh(ModelCatalogService())

    rejection = next(finding for finding in snapshot.rejected if finding["model"] == "openai/gpt-5.4-mini")
    assert rejection["kind"] == "zero_rate"
    assert rejection["field"] == "service_tier_cost_per_1k_tokens.priority.input"


def test_zero_long_context_service_tier_rate_rejects_model_when_effective_rate_nonzero(monkeypatch):
    raw_map = {key: dict(entry) for key, entry in _LITELLM_MAP.items()}
    raw_map["gemini/gemini-2.5-pro"]["output_cost_per_token_above_200k_tokens_priority"] = 0.0
    _patch_sources(monkeypatch, raw_map=raw_map)
    snapshot = _refresh(ModelCatalogService())

    rejection = next(finding for finding in snapshot.rejected if finding["model"] == "gemini/gemini-2.5-pro")
    assert rejection["kind"] == "zero_rate"
    assert rejection["field"] == "long_context_service_tier_cost_per_1k_tokens.priority.output"


def test_shrinking_context_window_applies_without_warning(monkeypatch):
    raw_map = {key: dict(entry) for key, entry in _LITELLM_MAP.items()}
    raw_map["gpt-5.5"]["max_input_tokens"] = 272000
    _patch_sources(monkeypatch, raw_map=raw_map)
    snapshot = _refresh(ModelCatalogService())
    assert not any(
        finding["kind"] == "limit_shrunk"
        and finding["model"] == "openai/gpt-5.5"
        and finding["field"] == "context_window"
        for finding in snapshot.warnings
    )
    assert get_model_spec("openai/gpt-5.5").context_window == 272000


def test_models_dev_disagreement_is_non_blocking_and_applies(monkeypatch):
    info_logs: list[dict] = []
    warning_logs: list[str] = []
    metrics: list[tuple[str, list[str] | None]] = []
    monkeypatch.setattr(
        model_catalog.logger,
        "info",
        lambda message, **kwargs: info_logs.append({"message": str(message), **kwargs}),
    )
    monkeypatch.setattr(
        model_catalog.logger,
        "warning",
        lambda message, **_kwargs: warning_logs.append(str(message)),
    )
    monkeypatch.setattr(
        model_catalog,
        "safe_increment",
        lambda metric, tags=None: metrics.append((metric, tags)),
    )
    models_dev = json.loads(json.dumps(_MODELS_DEV))
    models_dev["openai"]["models"]["gpt-5.5"]["cost"]["input"] = 7  # $7/1M vs applied $5/1M
    _patch_sources(monkeypatch, models_dev=models_dev)
    snapshot = _refresh(ModelCatalogService())
    warning = next(
        finding
        for finding in snapshot.warnings
        if finding["model"] == "openai/gpt-5.5" and finding["kind"] == "models_dev_disagreement"
    )
    assert warning["field"] == "cost_per_1k_tokens.input"
    assert get_model_spec("openai/gpt-5.5").cost_per_1k_tokens["input"] == pytest.approx(0.005)
    assert warning_logs == []
    refresh_log = next(log for log in info_logs if log["event"] == "model_catalog.refreshed")
    assert refresh_log["data"]["warnings"] == len(snapshot.warnings)
    assert refresh_log["data"]["non_blocking_findings"] == len(snapshot.warnings)
    assert ("model_catalog.warning", ["kind:models_dev_disagreement"]) in metrics


def test_openrouter_source_updates_curated_and_discovers_new_catalog_models(monkeypatch):
    _patch_sources(monkeypatch, openrouter=_OPENROUTER_MODELS)

    snapshot = _refresh(ModelCatalogService())

    assert snapshot.provenance["openrouter/openai/gpt-5.4-nano"] == "openrouter"
    assert snapshot.facts["openrouter/openai/gpt-5.4-nano"].max_tokens == 128000
    curated_spec = get_model_spec("openrouter/openai/gpt-5.4-nano")
    assert curated_spec is not None
    assert curated_spec.supports_top_p is True
    # Neither the code registry nor OpenRouter publishes a cache-write rate for
    # this route, so nothing is retained and billing falls back to 2x input.
    assert curated_spec.cost_per_1k_tokens["cache_write"] is None
    estimated = compute_cost(
        model_name="openrouter/openai/gpt-5.4-nano",
        input_tokens=0,
        output_tokens=0,
        cache_write_tokens=1_000,
    )
    assert estimated["cache_write_cost_usd"] == pytest.approx(2 * curated_spec.cost_per_1k_tokens["input"], abs=1e-12)
    discovered_id = "openrouter/not-curated/model"
    assert "openrouter/not-curated/model" not in snapshot.facts
    assert discovered_id in snapshot.discovered
    assert discovered_id in get_catalog_model_ids()
    assert discovered_id in get_known_model_ids()
    assert discovered_id not in get_agentflow_model_catalog_ids()
    assert discovered_id not in get_supported_model_ids()
    assert is_supported_model(discovered_id) is False
    assert normalize_supported_model_id(discovered_id) == discovered_id
    spec = get_model_spec(discovered_id)
    assert spec is not None
    assert spec.catalog_source == "openrouter"
    assert spec.provider == "openrouter"
    assert spec.supports_vision is True
    assert spec.supports_tools is True
    assert spec.supports_top_p is False
    assert spec.supports_json_schema_response_format is True
    assert spec.supported_text_verbosity == ("low", "medium", "high")
    assert spec.context_window == 12345
    assert spec.max_tokens == 6789
    assert spec.cost_per_1k_tokens == {
        "input": 0.0001,
        "output": 0.0002,
        "cached": None,
        "cache_write": None,
    }

    positive_id = "openrouter/positive/model"
    positive_spec = get_model_spec(positive_id)
    assert positive_id in snapshot.discovered
    assert positive_spec is not None
    assert positive_spec.supports_top_p is True
    assert positive_spec.cost_per_1k_tokens["cache_write"] == 0.0
    zero_write_cost = compute_cost(
        model_name=positive_id,
        input_tokens=0,
        output_tokens=0,
        cache_write_tokens=1_000,
    )
    assert zero_write_cost["cache_write_cost_usd"] == 0.0
    assert zero_write_cost["total_cost_usd"] == 0.0


def test_openrouter_source_cannot_unpublish_a_code_published_cache_rate(monkeypatch):
    """A refresh that drops a pinned cache rate keeps the code rate, loudly.

    Without this the route bills its next cache-writing turn off an estimate
    rather than the rate we publish for it — and before the conservative billing
    backstop existed, that turn failed outright after the tokens were spent.
    """
    canonical_id = "openrouter/anthropic/claude-sonnet-4.6"
    code_rates = get_code_model_spec(canonical_id).cost_per_1k_tokens
    assert code_rates["cache_write"] == pytest.approx(0.00375)
    openrouter = {
        "anthropic/claude-sonnet-4.6": {
            "id": "anthropic/claude-sonnet-4.6",
            "pricing": {
                # input_cache_write deliberately absent.
                "prompt": "0.0000035",
                "completion": "0.000015",
                "input_cache_read": "0.0000003",
            },
            "context_length": 1_000_000,
            "top_provider": {"max_completion_tokens": 64_000},
        }
    }
    _patch_sources(monkeypatch, openrouter=openrouter)

    snapshot = _refresh(ModelCatalogService())

    assert snapshot.provenance[canonical_id] == "openrouter"
    applied_rates = get_model_spec(canonical_id).cost_per_1k_tokens
    # The refresh's own input rate still lands; only the dropped bucket reverts.
    assert applied_rates["input"] == pytest.approx(0.0035)
    assert applied_rates["cache_write"] == pytest.approx(code_rates["cache_write"])
    assert snapshot.facts[canonical_id].cost_per_1k_tokens["cache_write"] == pytest.approx(code_rates["cache_write"])
    assert [finding for finding in snapshot.rejected if finding["model"] == canonical_id] == []
    assert [finding for finding in snapshot.warnings if finding["model"] == canonical_id] == [
        {
            "model": canonical_id,
            "field": "cost_per_1k_tokens.cache_write",
            "kind": "retained_published_rate",
            "code_value": pytest.approx(code_rates["cache_write"]),
            "applied_value": pytest.approx(code_rates["cache_write"]),
        }
    ]
    # The route bills its published rate, not a conservative estimate.
    breakdown = compute_cost(model_name=canonical_id, input_tokens=0, output_tokens=0, cache_write_tokens=1_000)
    assert breakdown["cache_write_cost_usd"] == pytest.approx(0.00375, abs=1e-12)


def test_openrouter_source_can_unpublish_a_cache_rate_the_code_registry_leaves_none(monkeypatch):
    """Stale dynamic overlays stay clearable — retention protects code rates only."""
    canonical_id = "openrouter/x-ai/grok-4.3"
    assert get_code_model_spec(canonical_id).cost_per_1k_tokens["cache_write"] is None
    entry = {
        "id": "x-ai/grok-4.3",
        "pricing": {
            "prompt": "0.00000125",
            "completion": "0.0000025",
            "input_cache_read": "0.0000002",
            "input_cache_write": "0.0000015",
        },
        "context_length": 1_000_000,
        "top_provider": {"max_completion_tokens": 64_000},
    }
    _patch_sources(monkeypatch, openrouter={"x-ai/grok-4.3": entry})
    service = ModelCatalogService()
    _refresh(service)
    assert get_model_spec(canonical_id).cost_per_1k_tokens["cache_write"] == pytest.approx(0.0015)

    without_cache_write = {**entry, "pricing": {k: v for k, v in entry["pricing"].items() if k != "input_cache_write"}}
    _patch_sources(monkeypatch, openrouter={"x-ai/grok-4.3": without_cache_write})
    snapshot = _refresh(service)

    assert get_model_spec(canonical_id).cost_per_1k_tokens["cache_write"] is None
    assert [finding for finding in snapshot.warnings if finding["model"] == canonical_id] == []


@pytest.mark.parametrize(
    ("route_provider", "raw_model_id"),
    [("xai", "grok-discovered"), ("gemini", "gemini-discovered")],
)
def test_discovery_drops_cache_write_for_providers_without_cache_creation(route_provider, raw_model_id):
    """xAI and Google publish no usable cache-creation operation.

    Allowlisted models of these providers already carry ``cache_write: None``, so
    a discovered sibling that picks an upstream cache-write price up would bill a
    bucket the provider never charges.
    """
    discovered, rejected, _warnings = model_catalog._discover_litellm_models(
        {
            raw_model_id: {
                "litellm_provider": route_provider,
                "mode": "chat",
                "input_cost_per_token": 0.000001,
                "output_cost_per_token": 0.000002,
                "cache_read_input_token_cost": 0.0000001,
                "cache_creation_input_token_cost": 0.00000125,
                "max_input_tokens": 128000,
            }
        },
        fetched_at="2026-08-22T00:00:00+00:00",
        static_model_ids=set(),
    )

    assert rejected == []
    spec = next(iter(discovered.values()))
    assert spec.cost_per_1k_tokens["cached"] == pytest.approx(0.0001)
    assert spec.cost_per_1k_tokens["cache_write"] is None


@pytest.mark.parametrize("missing_bucket", ["input_cost_per_token", "output_cost_per_token"])
def test_litellm_discovery_rejects_models_without_required_prices(missing_bucket):
    entry = {
        "litellm_provider": "openai",
        "mode": "chat",
        "input_cost_per_token": 0.000001,
        "output_cost_per_token": 0.000002,
        "max_input_tokens": 128000,
    }
    del entry[missing_bucket]

    discovered, rejected, _warnings = model_catalog._discover_litellm_models(
        {"unpriced-model": entry},
        fetched_at="2026-08-22T00:00:00+00:00",
        static_model_ids=set(),
    )

    assert discovered == {}
    assert rejected == [
        {
            "source": "litellm",
            "model": "openai/unpriced-model",
            "kind": "missing_price",
            "field": "discovered",
            "reason": "model lacks required live input/output pricing facts",
        }
    ]


def test_litellm_source_discovers_new_direct_provider_models(monkeypatch):
    raw_map = dict(_LITELLM_MAP)
    raw_map["gpt-6-preview"] = {
        "litellm_provider": "openai",
        "mode": "chat",
        "input_cost_per_token": 0.000009,
        "output_cost_per_token": 0.00003,
        "cache_read_input_token_cost": 0.0000009,
        "cache_creation_input_token_cost": 0.000009,
        "max_input_tokens": 512000,
        "max_output_tokens": 65536,
        "supports_vision": True,
        "supports_function_calling": True,
        "supports_response_schema": True,
        "supports_prompt_caching": True,
        "supports_reasoning": True,
        "supported_openai_params": ["response_format", "verbosity"],
    }
    raw_map["openrouter/example-live-model"] = {
        **raw_map["gpt-6-preview"],
        "litellm_provider": "openrouter",
    }
    raw_map["gemini-future"] = {
        **raw_map["gpt-6-preview"],
        "litellm_provider": "gemini",
    }
    _patch_sources(monkeypatch, raw_map=raw_map, openrouter={})

    snapshot = _refresh(ModelCatalogService())

    discovered_id = "openai/gpt-6-preview"
    live_openrouter_id = "openrouter/example-live-model"
    assert discovered_id in snapshot.discovered
    assert live_openrouter_id in snapshot.discovered
    assert discovered_id in get_catalog_model_ids()
    assert discovered_id in get_known_model_ids()
    assert discovered_id in get_agentflow_model_catalog_ids()
    assert live_openrouter_id in get_agentflow_model_catalog_ids()
    assert discovered_id not in get_supported_model_ids()
    assert is_supported_model(discovered_id) is False
    assert normalize_supported_model_id(discovered_id) == discovered_id
    spec = get_model_spec(discovered_id)
    assert spec is not None
    assert spec.catalog_source == "litellm"
    assert spec.provider == "openai"
    assert spec.context_window == 512000
    assert spec.max_tokens == 65536
    assert spec.supports_vision is True
    assert spec.supports_tools is True
    assert spec.supports_top_p is False
    assert spec.supports_json_schema_response_format is True
    assert spec.supported_reasoning_efforts == ["none", "low", "medium", "high"]
    assert spec.supported_text_verbosity == ("low", "medium", "high")
    assert spec.cost_per_1k_tokens == {
        "input": 0.009,
        "output": 0.03,
        "cached": 0.0009,
        "cache_write": 0.009,
    }
    gemini_spec = get_model_spec("gemini/gemini-future")
    assert gemini_spec is not None
    assert gemini_spec.cost_per_1k_tokens["cache_write"] is None


def test_litellm_live_set_is_authoritative_and_aliases_collapse_to_one_model(monkeypatch):
    raw_map = dict(_LITELLM_MAP)
    raw_map["claude-sonnet-4-5"] = dict(raw_map["claude-sonnet-4-5-20250929"])
    _patch_sources(monkeypatch, raw_map=raw_map, openrouter={})

    snapshot = _refresh(ModelCatalogService())

    alias_id = "anthropic/claude-sonnet-4-5"
    canonical_id = "anthropic/claude-sonnet-4-5-20250929"
    live_catalog_ids = get_agentflow_model_catalog_ids()

    assert get_canonical_model_id(alias_id) == canonical_id
    assert alias_id not in snapshot.discovered
    assert alias_id not in live_catalog_ids
    assert live_catalog_ids.count(canonical_id) == 1
    assert "anthropic/claude-opus-4-7" not in live_catalog_ids
    assert "openai/gpt-6-preview" not in live_catalog_ids


def test_generic_response_format_parameter_does_not_imply_json_schema_support(monkeypatch):
    raw_map = dict(_LITELLM_MAP)
    raw_map["generic-format-model"] = {
        "litellm_provider": "openai",
        "mode": "chat",
        "input_cost_per_token": 0.000001,
        "output_cost_per_token": 0.000002,
        "max_input_tokens": 128000,
        "supported_openai_params": ["response_format"],
    }
    _patch_sources(monkeypatch, raw_map=raw_map, openrouter={})

    _refresh(ModelCatalogService())

    spec = get_model_spec("openai/generic-format-model")
    assert spec is not None
    assert spec.supports_json_schema_response_format is False


def test_litellm_tool_capability_requires_explicit_function_calling_support(monkeypatch):
    raw_map = dict(_LITELLM_MAP)
    raw_map["gpt-no-tools"] = {
        "litellm_provider": "openai",
        "mode": "chat",
        "input_cost_per_token": 0.000009,
        "output_cost_per_token": 0.00003,
        "max_input_tokens": 128000,
        "supports_function_calling": False,
        "supported_openai_params": ["tools"],
    }
    raw_map["gpt-unverified-tools"] = {
        "litellm_provider": "openai",
        "mode": "chat",
        "input_cost_per_token": 0.000009,
        "output_cost_per_token": 0.00003,
        "max_input_tokens": 128000,
        "supported_openai_params": ["tools"],
    }
    _patch_sources(monkeypatch, raw_map=raw_map, openrouter={})

    _refresh(ModelCatalogService())

    for model_id in ("openai/gpt-no-tools", "openai/gpt-unverified-tools"):
        spec = get_model_spec(model_id)
        assert spec is not None
        assert spec.supports_tools is False


def test_discovered_sampling_capabilities_are_explicit_and_fail_closed(monkeypatch):
    raw_map = dict(_LITELLM_MAP)
    raw_map["gpt-6-top-p"] = {
        **raw_map["gpt-5.5"],
        "supported_openai_params": ["top_p", "temperature", "stream"],
    }
    raw_map["gpt-6-missing-top-p-metadata"] = {
        **raw_map["gpt-5.5"],
    }
    raw_map["gpt-6-malformed-top-p-metadata"] = {
        **raw_map["gpt-5.5"],
        "supported_openai_params": ["top_p", 42],
    }
    raw_map["gpt-6-whitespace-top-p-metadata"] = {
        **raw_map["gpt-5.5"],
        "supported_openai_params": [" top_p "],
    }
    raw_map["gpt-6-sampling-disabled"] = {
        **raw_map["gpt-5.5"],
        "supported_openai_params": ["top_p"],
        "supports_sampling_params": False,
    }
    _patch_sources(monkeypatch, raw_map=raw_map, openrouter={})

    snapshot = _refresh(ModelCatalogService())

    assert get_model_spec("openai/gpt-6-top-p").supported_sampling_params == frozenset({"top_p", "temperature"})
    assert get_model_spec("openai/gpt-6-missing-top-p-metadata").supported_sampling_params == frozenset()
    assert get_model_spec("openai/gpt-6-malformed-top-p-metadata").supported_sampling_params == frozenset()
    assert get_model_spec("openai/gpt-6-whitespace-top-p-metadata").supported_sampling_params == frozenset()
    assert get_model_spec("openai/gpt-6-sampling-disabled").supported_sampling_params == frozenset()
    assert {
        (finding["model"], finding["kind"])
        for finding in snapshot.warnings
        if finding["field"] == "supported_sampling_params"
    } == {
        ("openai/gpt-6-missing-top-p-metadata", "missing_capability_metadata"),
        ("openai/gpt-6-malformed-top-p-metadata", "invalid_capability_metadata"),
        ("openai/gpt-6-whitespace-top-p-metadata", "invalid_capability_metadata"),
    }


def test_discovered_capability_conflicts_fail_closed(monkeypatch):
    model_id = "openrouter/conflicting/model"
    existing = model_catalog.ModelSpec(
        name="Existing",
        context_window=1024,
        provider="openrouter",
        supported_sampling_params=frozenset({"top_p"}),
        released_at="2026-08-19",
        catalog_source="litellm",
    )
    incoming = model_catalog.ModelSpec(
        name="Incoming",
        context_window=1024,
        provider="openrouter",
        supported_sampling_params=frozenset(),
        released_at="2026-08-19",
        catalog_source="openrouter",
    )
    target = {model_id: existing}
    rejections: list[dict] = []
    warnings: list[dict] = []

    model_catalog._merge_discovered_models(
        target,
        rejections,
        incoming={model_id: incoming},
        target_warnings=warnings,
    )

    assert target[model_id].supports_top_p is False
    assert rejections == []
    assert warnings[0]["kind"] == "conflicting_capability_metadata"


def test_malformed_litellm_discovered_model_id_is_rejected_without_failing_refresh(monkeypatch):
    raw_map = dict(_LITELLM_MAP)
    raw_map["bad model"] = {
        "litellm_provider": "openai",
        "mode": "chat",
    }
    _patch_sources(monkeypatch, raw_map=raw_map, openrouter={})

    snapshot = _refresh(ModelCatalogService())

    assert get_active_catalog_snapshot_id() == snapshot.snapshot_id
    assert "openai/bad model" not in get_catalog_model_ids()
    rejection = next(finding for finding in snapshot.rejected if finding["model"] == "openai/bad model")
    assert rejection["kind"] == "invalid_model_id"
    assert rejection["source"] == "litellm"


def test_malformed_openrouter_discovered_model_id_is_rejected_without_failing_refresh(monkeypatch):
    openrouter = dict(_OPENROUTER_MODELS)
    openrouter["bad model"] = {}
    _patch_sources(monkeypatch, openrouter=openrouter)

    snapshot = _refresh(ModelCatalogService())

    assert get_active_catalog_snapshot_id() == snapshot.snapshot_id
    assert "openrouter/bad model" not in get_catalog_model_ids()
    rejection = next(finding for finding in snapshot.rejected if finding["model"] == "openrouter/bad model")
    assert rejection["kind"] == "invalid_model_id"
    assert rejection["source"] == "openrouter"


def test_openrouter_optional_source_absent_keeps_code_registry(monkeypatch):
    _patch_sources(monkeypatch, openrouter=None)

    snapshot = _refresh(ModelCatalogService())

    assert snapshot.provenance["openrouter/openai/gpt-5.4-nano"] == "code"
    assert not any(model_id.startswith("openrouter/") for model_id in snapshot.facts)
    assert get_model_spec("openrouter/openai/gpt-5.4-nano").cost_per_1k_tokens["input"] == pytest.approx(0.0002)


# ---------------------------------------------------------------------------
# Overlay application and service lifecycle
# ---------------------------------------------------------------------------


def test_overlay_applies_to_canonical_bare_and_snapshot_aliases(monkeypatch):
    _patch_sources(monkeypatch, xai=_XAI_MODELS)
    _refresh(ModelCatalogService())
    assert get_model_spec("openai/gpt-5.4-mini").context_window == 272000
    assert get_model_spec("gpt-5.4-mini").context_window == 272000
    # OpenAI dated snapshot aliases resolve to the same overlaid spec.
    assert get_model_spec("gpt-5.4-mini-2026-03-17").context_window == 272000
    assert get_model_spec("openai/gpt-5.4-mini-2026-03-17").context_window == 272000
    assert get_model_spec("xai/grok-3").max_tokens == 131072
    assert get_model_spec("grok-3").max_tokens == 131072


def test_overlay_keeps_code_owned_fields(monkeypatch):
    _patch_sources(monkeypatch)
    _refresh(ModelCatalogService())
    code_spec = get_code_model_spec("openai/gpt-5.4-mini")
    effective = get_model_spec("openai/gpt-5.4-mini")
    assert effective.name == code_spec.name
    assert effective.supports_vision == code_spec.supports_vision
    assert effective.supports_tools == code_spec.supports_tools
    assert effective.supported_reasoning_efforts == code_spec.supported_reasoning_efforts
    assert effective.default_temperature == code_spec.default_temperature


def test_allowlist_unaffected_by_overlay(monkeypatch):
    ids_before = get_supported_model_ids()
    schema_extra = SupportedModelId.__metadata__[1].json_schema_extra
    assert callable(schema_extra)
    schema_before: dict[str, object] = {}
    schema_extra(schema_before)
    _patch_sources(monkeypatch)
    _refresh(ModelCatalogService())
    assert get_supported_model_ids() == ids_before
    schema_after: dict[str, object] = {}
    schema_extra(schema_after)
    assert schema_after == schema_before
    assert is_supported_model("openai/gpt-5.5")
    assert not is_supported_model("openai/not-a-model")


def test_clear_spec_overrides_restores_code_values(monkeypatch):
    raw_map = dict(_LITELLM_MAP)
    raw_map["gpt-5.5"] = dict(raw_map["gpt-5.5"])
    code_context_window = get_code_model_spec("openai/gpt-5.5").context_window
    overlay_context_window = 272000
    raw_map["gpt-5.5"]["max_input_tokens"] = overlay_context_window
    _patch_sources(monkeypatch, raw_map=raw_map)
    service = ModelCatalogService()
    _refresh(service)
    assert get_model_spec("openai/gpt-5.5").context_window == overlay_context_window
    service.clear()
    assert get_model_spec("openai/gpt-5.5").context_window == code_context_window
    assert get_active_catalog_snapshot_id() is None
    assert get_agentflow_model_catalog_ids() == []
    assert service.status()["snapshot_active"] is False


def test_refresh_persists_snapshot_and_startup_load_restores_it(monkeypatch):
    _patch_sources(monkeypatch, openrouter=_OPENROUTER_MODELS)
    path = Path(config_settings.MODEL_CATALOG_SNAPSHOT_PATH)
    service = ModelCatalogService()

    snapshot = _refresh(service)

    assert path.exists()
    assert snapshot.discovered
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["schema_version"] == 5
    assert "available_model_ids" in payload["snapshot"]
    assert "discovered_provenance" not in payload["snapshot"]
    assert "thinking_mechanism" not in payload["snapshot"]["discovered"]["openrouter/not-curated/model"]
    assert service.status()["persisted_snapshot_path"] == str(path)
    clear_spec_overrides()

    restored = ModelCatalogService()

    assert restored.load_persisted_snapshot() is True
    assert get_active_catalog_snapshot_id() == snapshot.snapshot_id
    assert "openrouter/not-curated/model" in get_catalog_model_ids()
    assert get_agentflow_model_catalog_ids() == []
    assert get_model_spec("openrouter/not-curated/model").context_window == 12345
    assert get_model_spec("openrouter/not-curated/model").supports_tools is True
    status = restored.status()
    assert status["persisted_snapshot_loaded"] is True
    assert status["persisted_snapshot_last_error"] is None
    restored.clear()
    assert restored.status()["persisted_snapshot_loaded"] is False


def test_corrupt_persisted_snapshot_is_rejected_without_overlay():
    path = Path(config_settings.MODEL_CATALOG_SNAPSHOT_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not-json", encoding="utf-8")
    service = ModelCatalogService()

    assert service.load_persisted_snapshot() is False

    status = service.status()
    assert get_active_catalog_snapshot_id() is None
    assert status["snapshot_active"] is False
    assert status["persisted_snapshot_loaded"] is False
    assert status["persisted_snapshot_path"] == str(path)
    assert status["persisted_snapshot_last_error"]


def test_oversized_persisted_snapshot_is_rejected_without_reading(monkeypatch):
    path = Path(config_settings.MODEL_CATALOG_SNAPSHOT_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(model_catalog, "_PERSISTED_SNAPSHOT_MAX_BYTES", 8)
    path.write_text("x" * 9, encoding="utf-8")
    service = ModelCatalogService()

    assert service.load_persisted_snapshot() is False

    status = service.status()
    assert status["snapshot_active"] is False
    assert "too large" in status["persisted_snapshot_last_error"]


def test_malformed_persisted_snapshot_entries_are_rejected(monkeypatch):
    _patch_sources(monkeypatch)
    path = Path(config_settings.MODEL_CATALOG_SNAPSHOT_PATH)
    _refresh(ModelCatalogService())
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["snapshot"]["facts"]["openai/not-a-code-model"] = payload["snapshot"]["facts"]["openai/gpt-5.5"]
    path.write_text(json.dumps(payload), encoding="utf-8")
    clear_spec_overrides()
    service = ModelCatalogService()

    assert service.load_persisted_snapshot() is False

    status = service.status()
    assert status["snapshot_active"] is False
    assert "unknown code-owned model ids" in status["persisted_snapshot_last_error"]


def test_malformed_persisted_provenance_values_are_rejected(monkeypatch):
    _patch_sources(monkeypatch)
    path = Path(config_settings.MODEL_CATALOG_SNAPSHOT_PATH)
    _refresh(ModelCatalogService())
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["snapshot"]["provenance"]["openai/gpt-5.5"] = " litellm "
    path.write_text(json.dumps(payload), encoding="utf-8")
    clear_spec_overrides()
    service = ModelCatalogService()

    assert service.load_persisted_snapshot() is False

    status = service.status()
    assert status["snapshot_active"] is False
    assert "non-empty exact strings" in status["persisted_snapshot_last_error"]


@pytest.mark.parametrize(("bucket", "value"), [("input", None), ("output", None), ("input", float("inf"))])
def test_malformed_persisted_required_rate_values_are_rejected(monkeypatch, bucket, value):
    _patch_sources(monkeypatch)
    path = Path(config_settings.MODEL_CATALOG_SNAPSHOT_PATH)
    _refresh(ModelCatalogService())
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["snapshot"]["facts"]["openai/gpt-5.5"]["cost_per_1k_tokens"][bucket] = value
    path.write_text(json.dumps(payload), encoding="utf-8")
    clear_spec_overrides()
    service = ModelCatalogService()

    assert service.load_persisted_snapshot() is False

    status = service.status()
    assert status["snapshot_active"] is False
    assert "invalid base rates" in status["persisted_snapshot_last_error"]


def test_persisted_rate_table_missing_an_optional_bucket_is_rejected(monkeypatch):
    """A dropped bucket is malformed, not a second spelling of "unpublished".

    Billing fails closed on a ``None`` rate, so an absent key would give that
    signal two representations — and a snapshot that lost one on the way to
    disk would look like a supported operation with no rate.
    """
    _patch_sources(monkeypatch)
    path = Path(config_settings.MODEL_CATALOG_SNAPSHOT_PATH)
    _refresh(ModelCatalogService())
    payload = json.loads(path.read_text(encoding="utf-8"))
    del payload["snapshot"]["facts"]["openai/gpt-5.5"]["cost_per_1k_tokens"]["cache_write"]
    path.write_text(json.dumps(payload), encoding="utf-8")
    clear_spec_overrides()
    service = ModelCatalogService()

    assert service.load_persisted_snapshot() is False
    assert "invalid base rates" in service.status()["persisted_snapshot_last_error"]


def test_malformed_persisted_findings_are_rejected(monkeypatch):
    _patch_sources(monkeypatch)
    path = Path(config_settings.MODEL_CATALOG_SNAPSHOT_PATH)
    _refresh(ModelCatalogService())
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["snapshot"]["warnings"] = [{"model": " openai/gpt-5.5 ", "field": "cost", "kind": "warning"}]
    path.write_text(json.dumps(payload), encoding="utf-8")
    clear_spec_overrides()
    service = ModelCatalogService()

    assert service.load_persisted_snapshot() is False

    status = service.status()
    assert status["snapshot_active"] is False
    assert "invalid finding 'model'" in status["persisted_snapshot_last_error"]


def test_malformed_persisted_discovered_spec_is_rejected(monkeypatch):
    _patch_sources(monkeypatch, openrouter=_OPENROUTER_MODELS)
    path = Path(config_settings.MODEL_CATALOG_SNAPSHOT_PATH)
    _refresh(ModelCatalogService())
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["snapshot"]["discovered"]["openrouter/not-curated/model"]["context_window"] = "12345"
    path.write_text(json.dumps(payload), encoding="utf-8")
    clear_spec_overrides()
    service = ModelCatalogService()

    assert service.load_persisted_snapshot() is False

    status = service.status()
    assert status["snapshot_active"] is False
    assert "invalid context window" in status["persisted_snapshot_last_error"]


def test_malformed_persisted_discovered_provider_is_rejected(monkeypatch):
    _patch_sources(monkeypatch, openrouter=_OPENROUTER_MODELS)
    path = Path(config_settings.MODEL_CATALOG_SNAPSHOT_PATH)
    _refresh(ModelCatalogService())
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["snapshot"]["discovered"]["openrouter/not-curated/model"]["provider"] = " openrouter "
    path.write_text(json.dumps(payload), encoding="utf-8")
    clear_spec_overrides()
    service = ModelCatalogService()

    assert service.load_persisted_snapshot() is False

    status = service.status()
    assert status["snapshot_active"] is False
    assert "invalid provider" in status["persisted_snapshot_last_error"]


def test_persisted_discovered_spec_requires_exact_tool_capability(monkeypatch):
    _patch_sources(monkeypatch, openrouter=_OPENROUTER_MODELS)
    path = Path(config_settings.MODEL_CATALOG_SNAPSHOT_PATH)
    _refresh(ModelCatalogService())
    payload = json.loads(path.read_text(encoding="utf-8"))
    del payload["snapshot"]["discovered"]["openrouter/not-curated/model"]["supports_tools"]
    path.write_text(json.dumps(payload), encoding="utf-8")
    clear_spec_overrides()
    service = ModelCatalogService()

    assert service.load_persisted_snapshot() is False
    assert "missing supports_tools" in service.status()["persisted_snapshot_last_error"]


def test_persisted_discovered_spec_requires_exact_sampling_capability_set(monkeypatch):
    _patch_sources(monkeypatch, openrouter=_OPENROUTER_MODELS)
    path = Path(config_settings.MODEL_CATALOG_SNAPSHOT_PATH)
    _refresh(ModelCatalogService())
    payload = json.loads(path.read_text(encoding="utf-8"))
    del payload["snapshot"]["discovered"]["openrouter/not-curated/model"]["supported_sampling_params"]
    path.write_text(json.dumps(payload), encoding="utf-8")
    clear_spec_overrides()
    service = ModelCatalogService()

    assert service.load_persisted_snapshot() is False
    assert "missing supported_sampling_params" in service.status()["persisted_snapshot_last_error"]


def test_persisted_discovered_spec_rejects_invalid_sampling_capability_set(monkeypatch):
    _patch_sources(monkeypatch, openrouter=_OPENROUTER_MODELS)
    path = Path(config_settings.MODEL_CATALOG_SNAPSHOT_PATH)
    _refresh(ModelCatalogService())
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["snapshot"]["discovered"]["openrouter/not-curated/model"]["supported_sampling_params"] = [
        "top_p",
        "unknown_parameter",
    ]
    path.write_text(json.dumps(payload), encoding="utf-8")
    clear_spec_overrides()
    service = ModelCatalogService()

    assert service.load_persisted_snapshot() is False
    assert "invalid supported_sampling_params" in service.status()["persisted_snapshot_last_error"]


def test_schema_three_snapshot_is_rejected_without_replacing_active_catalog(monkeypatch):
    _patch_sources(monkeypatch, openrouter=_OPENROUTER_MODELS)
    path = Path(config_settings.MODEL_CATALOG_SNAPSHOT_PATH)
    service = ModelCatalogService()
    active = _refresh(service)
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["schema_version"] = 3
    path.write_text(json.dumps(payload), encoding="utf-8")

    assert service.load_persisted_snapshot() is False
    status = service.status()
    assert status["snapshot_active"] is True
    assert status["snapshot_id"] == active.snapshot_id
    assert "schema version is unsupported" in status["persisted_snapshot_last_error"]


def test_apply_failure_does_not_replace_active_snapshot(monkeypatch):
    _patch_sources(monkeypatch, ref="firstref00001")
    service = ModelCatalogService()
    first = _refresh(service)
    _patch_sources(monkeypatch, ref="secondref0002")

    def fail_apply(snapshot):
        raise ValueError("invalid discovered model")

    monkeypatch.setattr(service, "_apply", fail_apply)

    with pytest.raises(ModelCatalogRefreshError, match="registry validation"):
        _refresh(service)

    assert service.active_snapshot_id == first.snapshot_id
    assert get_active_catalog_snapshot_id() == first.snapshot_id
    assert get_agentflow_model_catalog_ids() == []


def test_rollback_swaps_active_and_previous(monkeypatch):
    _patch_sources(monkeypatch, ref="firstref00001")
    service = ModelCatalogService()
    _refresh(service)
    _patch_sources(monkeypatch, ref="secondref0002")
    _refresh(service)
    assert get_active_catalog_snapshot_id() == "litellm:secondref0002"

    assert service.rollback() is True
    assert get_active_catalog_snapshot_id() == "litellm:firstref00001"
    assert get_model_spec("openai/gpt-5.5").context_window == 1050000
    assert get_agentflow_model_catalog_ids() == []

    # Rollback is a swap, so a second call returns to the newer snapshot.
    assert service.rollback() is True
    assert get_active_catalog_snapshot_id() == "litellm:secondref0002"


def test_rollback_without_previous_snapshot_returns_false():
    assert ModelCatalogService().rollback() is False


def test_refresh_disabled_by_kill_switch(monkeypatch):
    monkeypatch.setattr(config_settings, "MODEL_CATALOG_AUTO_REFRESH", False)
    with pytest.raises(ModelCatalogDisabledError):
        _refresh(ModelCatalogService())
    assert get_active_catalog_snapshot_id() is None


def test_catalog_refresh_interval_env_requires_positive_integer(monkeypatch):
    monkeypatch.setenv("MODEL_CATALOG_REFRESH_INTERVAL_SECONDS", "0")
    with pytest.raises(ValueError, match="MODEL_CATALOG_REFRESH_INTERVAL_SECONDS must be a positive integer"):
        config_settings._positive_int_env("MODEL_CATALOG_REFRESH_INTERVAL_SECONDS", "21600")

    monkeypatch.setenv("MODEL_CATALOG_REFRESH_INTERVAL_SECONDS", "-5")
    with pytest.raises(ValueError, match="MODEL_CATALOG_REFRESH_INTERVAL_SECONDS must be a positive integer"):
        config_settings._positive_int_env("MODEL_CATALOG_REFRESH_INTERVAL_SECONDS", "21600")


def test_catalog_refresh_interval_env_accepts_positive_integer(monkeypatch):
    monkeypatch.setenv("MODEL_CATALOG_REFRESH_INTERVAL_SECONDS", "60")
    assert config_settings._positive_int_env("MODEL_CATALOG_REFRESH_INTERVAL_SECONDS", "21600") == 60


def test_status_reports_drift_with_provenance(monkeypatch):
    _patch_sources(monkeypatch, xai=_XAI_MODELS)
    service = ModelCatalogService()
    _refresh(service)
    status = service.status()
    assert status["snapshot_active"] is True
    assert status["snapshot_id"] == "litellm:abc123def456"
    assert status["snapshot_stale"] is False
    assert status["snapshot_age_seconds"] is not None
    assert status["refresh_interval_seconds"] == config_settings.MODEL_CATALOG_REFRESH_INTERVAL_SECONDS
    assert status["applied_count"] == 9
    drift_by_key = {(entry["model"], entry["field"]): entry for entry in status["drift"]}
    grok_drift = drift_by_key[("xai/grok-3", "max_tokens")]
    assert grok_drift["code_value"] == 8192
    assert grok_drift["effective_value"] == 131072
    assert grok_drift["provenance"] == "xai"
    sonnet_tier_drift = drift_by_key[("anthropic/claude-sonnet-4-5-20250929", "long_context_token_threshold")]
    assert sonnet_tier_drift["provenance"] == "litellm"


def test_status_marks_snapshot_stale_after_two_refresh_intervals(monkeypatch):
    _patch_sources(monkeypatch, xai=_XAI_MODELS)
    monkeypatch.setattr(config_settings, "MODEL_CATALOG_REFRESH_INTERVAL_SECONDS", 60)
    service = ModelCatalogService()
    snapshot = _refresh(service)
    service._active = CatalogSnapshot(
        snapshot_id=snapshot.snapshot_id,
        fetched_at=(datetime.now(timezone.utc) - timedelta(seconds=121)).isoformat(),
        facts=snapshot.facts,
        provenance=snapshot.provenance,
        warnings=snapshot.warnings,
        rejected=snapshot.rejected,
    )

    status = service.status()

    assert status["snapshot_stale"] is True
    assert status["snapshot_age_seconds"] >= 120
    assert status["refresh_interval_seconds"] == 60
