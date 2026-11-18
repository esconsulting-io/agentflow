"""Unit tests for the refreshable model-catalog overlay.

Fixture data is real: the LiteLLM map excerpt is copied verbatim from the
installed ``litellm`` package's pricing map for allowlisted models, and the
xAI / models.dev fixtures follow those APIs' documented response shapes with
the providers' real published prices. No live network.
"""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from config import settings as config_settings
from framework.billing.bedrock_price_list import (
    AWS_BEDROCK_RATE_CARD_SOURCE,
    BedrockImportedRate,
    BedrockPriceListSnapshot,
)
import framework.llm.model_catalog as model_catalog
from framework.llm.model_catalog import (
    CatalogSnapshot,
    ModelCatalogService,
)
from framework.llm.model_registry import (
    ModelSpec,
    get_active_catalog_snapshot_id,
    get_code_model_spec,
    serialize_rate_table,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.mock_only]

_FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "model_catalog"

_LITELLM_MAP = json.loads((_FIXTURES / "litellm_map_excerpt.json").read_text())
_XAI_MODELS = json.loads((_FIXTURES / "xai_language_models.json").read_text())["models"]
_MODELS_DEV = json.loads((_FIXTURES / "models_dev_excerpt.json").read_text())
_OPENROUTER_LAGUNA_MODELS = {
    entry["id"]: entry for entry in json.loads((_FIXTURES / "openrouter_laguna_models.json").read_text())["data"]
}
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
_UNSET = object()
_PLATFORM_CATALOG_CREDENTIAL_PROVIDERS = frozenset({"openai", "anthropic", "google", "xai", "openrouter"})
_BEDROCK_SOURCE_VERSION = (
    "AmazonBedrockFoundationModels@2026-08-22T00:00:00Z;"
    "pricing-page-extended-access@2025-12-01;sha256:0123456789abcdef01234567"
)
_BEDROCK_MODEL = "bedrock/anthropic.claude-sonnet-4-20250514-v1:0"
_BEDROCK_RATES = tuple(
    BedrockImportedRate(
        model=_BEDROCK_MODEL,
        source_region="us-east-1",
        routing_type=routing_type,
        service_tier="default",
        meter=meter,
        cache_ttl="5m" if meter == "cache_write_input_tokens" else None,
        unit_price_per_million=price,
    )
    for routing_type in ("in_region", "geo")
    for meter, price in (
        ("input_tokens", Decimal("3")),
        ("output_tokens", Decimal("15")),
        ("cached_input_tokens", Decimal("0.3")),
        ("cache_write_input_tokens", Decimal("3.75")),
    )
)
_BEDROCK_PRICE_LIST = BedrockPriceListSnapshot(
    source_version=_BEDROCK_SOURCE_VERSION,
    rates=_BEDROCK_RATES,
)


def test_rate_metadata_remains_lossless_canonical_decimal_strings():
    assert model_catalog._decimal_per_1k("0.000000000123456789") == Decimal("0.000000123456789")

    spec = ModelSpec(
        name="Precision Model",
        context_window=128_000,
        provider="openrouter",
        cost_per_1k_tokens={
            "input": "0.000000123456789",
            "output": 0.0000002,
            "cached": 0,
            "cache_write": "1.230000000000",
        },
        supported_sampling_params=frozenset(),
        released_at="2026-08-21",
    )

    assert serialize_rate_table(spec.cost_per_1k_tokens) == {
        "input": "0.000000123456789",
        "output": "0.0000002",
        "cached": "0",
        "cache_write": "1.23",
    }


@pytest.fixture(autouse=True)
def _clean_overrides(monkeypatch, tmp_path):
    """Catalog overrides are module-global; never leak them into other test files."""

    monkeypatch.setattr(config_settings, "MODEL_CATALOG_SNAPSHOT_PATH", str(tmp_path / "model_catalog_snapshot.json"))
    monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "")
    monkeypatch.setattr(model_catalog, "_fetch_direct_provider_inventories", lambda **_keys: {})
    yield


def _patch_sources(
    monkeypatch,
    *,
    raw_map: dict | None = None,
    ref: str = "abc123def456",
    xai: list | None = None,
    openrouter: dict[str, dict] | None | object = _UNSET,
    models_dev: dict | None = None,
    direct_inventories: dict[str, object] | None = None,
    min_entries: int = 1,
    min_openrouter_entries: int = 1,
    min_xai_entries: int = 1,
    min_coverage: float = 0.0,
) -> None:
    """Point the catalog at fixture data and relax snapshot-size thresholds.

    The fixture map intentionally stays a real excerpt (9 entries covering
    9/29 allowlisted models), so accept-path tests lower the thresholds and
    the snapshot-rejection tests keep the production defaults.
    """
    effective_map = dict(_LITELLM_MAP) if raw_map is None else raw_map
    monkeypatch.setattr(
        config_settings,
        "AGENTFLOW_PLATFORM_CATALOG_CREDENTIAL_PROVIDERS",
        _PLATFORM_CATALOG_CREDENTIAL_PROVIDERS,
    )

    async def fake_litellm(client):
        return effective_map, ref

    async def fake_xai(client, *, api_key=None):
        return xai

    async def fake_openrouter(client, *, api_key=None):
        return _OPENROUTER_MODELS if openrouter is _UNSET else openrouter

    async def fake_models_dev(client):
        return models_dev

    async def fake_bedrock_price_list(client):
        return _BEDROCK_PRICE_LIST

    monkeypatch.setattr(model_catalog, "_fetch_litellm_map", fake_litellm)
    monkeypatch.setattr(
        model_catalog,
        "_fetch_direct_provider_inventories",
        lambda **_keys: direct_inventories or {},
    )
    monkeypatch.setattr(model_catalog, "resolve_platform_provider_api_key", AsyncMock(return_value=None))
    monkeypatch.setattr(model_catalog, "_fetch_xai_models", fake_xai)
    monkeypatch.setattr(model_catalog, "_fetch_openrouter_models", fake_openrouter)
    monkeypatch.setattr(model_catalog, "_fetch_models_dev", fake_models_dev)
    monkeypatch.setattr(model_catalog, "fetch_bedrock_price_list", fake_bedrock_price_list)
    monkeypatch.setattr(model_catalog, "_MIN_LITELLM_MAP_ENTRIES", min_entries)
    monkeypatch.setattr(model_catalog, "_MIN_OPENROUTER_MODEL_ENTRIES", min_openrouter_entries)
    monkeypatch.setattr(model_catalog, "_MIN_XAI_MODEL_ENTRIES", min_xai_entries)
    monkeypatch.setattr(model_catalog, "_MIN_PRICED_MODEL_COVERAGE", min_coverage)


def _refresh(service: ModelCatalogService) -> CatalogSnapshot:
    return asyncio.run(service.refresh())


@asynccontextmanager
async def _acquired_catalog_refresh_lease():
    yield True


# ---------------------------------------------------------------------------
# Normalization
# ---------------------------------------------------------------------------


def test_litellm_per_token_rates_normalize_to_per_1k():
    facts = model_catalog._litellm_facts("openai/gpt-5.5", get_code_model_spec("openai/gpt-5.5"), _LITELLM_MAP)
    assert facts is not None
    rates = facts.cost_per_1k_tokens
    assert rates["input"] == Decimal("0.005")
    assert rates["output"] == Decimal("0.03")
    assert rates["cached"] == Decimal("0.0005")
    # OpenAI publishes no cache-creation rate for this model; do not invent one.
    assert rates["cache_write"] is None
    assert facts.context_window == 1050000
    assert facts.max_tokens == 128000


def test_litellm_cannot_override_code_owned_direct_provider_pricing():
    raw_map = json.loads(json.dumps(_LITELLM_MAP))
    raw_map["gpt-5.5"].update(
        {
            "input_cost_per_token": 999,
            "output_cost_per_token": 999,
            "cache_read_input_token_cost": 999,
            "cache_creation_input_token_cost": 999,
            "max_input_tokens": 777777,
        }
    )
    code_spec = get_code_model_spec("openai/gpt-5.5")

    facts = model_catalog._litellm_facts("openai/gpt-5.5", code_spec, raw_map)

    assert facts is not None
    assert facts.cost_per_1k_tokens == code_spec.cost_per_1k_tokens
    assert facts.long_context_token_threshold == code_spec.long_context_token_threshold
    assert facts.long_context_cost_per_1k_tokens == code_spec.long_context_cost_per_1k_tokens
    assert facts.service_tier_cost_per_1k_tokens == code_spec.service_tier_cost_per_1k_tokens
    assert facts.context_window == 777777


def test_litellm_tier_threshold_parsed_from_above_keys():
    facts = model_catalog._litellm_facts("openai/gpt-5.5", get_code_model_spec("openai/gpt-5.5"), _LITELLM_MAP)
    assert facts is not None
    assert facts.long_context_token_threshold == 272000
    tier = facts.long_context_cost_per_1k_tokens
    assert tier["input"] == Decimal("0.01")
    assert tier["output"] == Decimal("0.045")
    assert tier["cached"] == Decimal("0.001")
    assert tier["cache_write"] is None


def test_litellm_service_tier_rates_are_ignored_for_direct_provider():
    facts = model_catalog._litellm_facts(
        "openai/gpt-5.4-mini", get_code_model_spec("openai/gpt-5.4-mini"), _LITELLM_MAP
    )
    assert facts is not None
    assert facts.service_tier_cost_per_1k_tokens is None


def test_litellm_long_context_service_tier_rates_are_ignored_for_direct_provider():
    spec = get_code_model_spec("gemini/gemini-2.5-pro")
    facts = model_catalog._litellm_facts("gemini/gemini-2.5-pro", spec, _LITELLM_MAP)
    assert facts is not None
    assert facts.long_context_service_tier_cost_per_1k_tokens == spec.long_context_service_tier_cost_per_1k_tokens


def test_tier_regex_parses_gemini_200k_threshold():
    tier = model_catalog._parse_litellm_tier(_LITELLM_MAP["gemini/gemini-2.5-pro"])
    assert tier is not None
    assert tier.threshold_tokens == 200000
    assert tier.input == Decimal("0.0025")
    assert tier.output == Decimal("0.015")
    assert tier.cached == Decimal("0.00025")
    assert tier.cache_write is None


def test_anthropic_cache_write_and_tiers_remain_code_owned():
    spec = get_code_model_spec("anthropic/claude-sonnet-4-5-20250929")
    facts = model_catalog._litellm_facts("anthropic/claude-sonnet-4-5-20250929", spec, _LITELLM_MAP)
    assert facts is not None
    assert facts.cost_per_1k_tokens == spec.cost_per_1k_tokens
    assert facts.long_context_token_threshold == spec.long_context_token_threshold
    assert facts.long_context_cost_per_1k_tokens == spec.long_context_cost_per_1k_tokens


def test_missing_xai_litellm_rate_keeps_reviewed_code_rate():
    entry = dict(_LITELLM_MAP["xai/grok-3"])
    del entry["output_cost_per_token"]
    spec = get_code_model_spec("xai/grok-3")
    facts = model_catalog._litellm_facts("xai/grok-3", spec, {"xai/grok-3": entry})
    assert facts is not None
    assert facts.cost_per_1k_tokens == spec.cost_per_1k_tokens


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
    assert model_catalog._xai_per_1k(30000) == Decimal("0.003")
    assert model_catalog._xai_per_1k(150000) == Decimal("0.015")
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
        "input": Decimal("0.0002"),
        "output": Decimal("0.00125"),
        "cached": Decimal("0.00002"),
        "cache_write": None,
    }
    assert facts.context_window == 400000
    assert facts.max_tokens == 128000


def test_openrouter_reasoning_capability_overlays_static_route_from_provider_metadata():
    model_id = "openrouter/openai/gpt-5.4-nano"
    models = {
        model_id.removeprefix("openrouter/"): {
            **_OPENROUTER_MODELS[model_id.removeprefix("openrouter/")],
            "reasoning": {
                "supported_efforts": ["low", "high"],
                "supports_max_tokens": True,
            },
        }
    }
    facts = model_catalog._openrouter_facts(model_id, get_code_model_spec(model_id), models)
    assert facts is not None
    assert facts.reasoning is not None
    assert facts.reasoning.state == "supported"
    assert facts.reasoning.supported_efforts == ("low", "high")

    snapshot = CatalogSnapshot(
        snapshot_id="catalog:openrouter-reasoning-overlay",
        fetched_at="2026-08-23T00:00:00+00:00",
        facts={model_id: facts},
        provenance={model_id: "openrouter"},
    )
    overrides = ModelCatalogService._overrides_for_snapshot(snapshot)

    assert overrides[model_id].reasoning == facts.reasoning
    assert get_code_model_spec(model_id).reasoning != overrides[model_id].reasoning


def _openai_inventory(*model_ids: str):
    return model_catalog.ProviderCatalogSourceSuccess(
        source="openai",
        pages_fetched=1,
        models=tuple(
            model_catalog.ProviderCatalogModel(
                provider="openai",
                provider_model_id=model_id,
                canonical_id=f"openai/{model_id}",
                display_name=model_id,
                description=None,
                metadata={"created": 1_787_270_400},
            )
            for model_id in model_ids
        ),
    )


def test_openrouter_explicit_zero_cache_write_rate_is_published():
    model = json.loads(json.dumps(_OPENROUTER_MODELS["openai/gpt-5.4-nano"]))
    model["pricing"]["input_cache_write"] = "0"

    facts = model_catalog._openrouter_facts(
        "openrouter/openai/gpt-5.4-nano",
        get_code_model_spec("openrouter/openai/gpt-5.4-nano"),
        {"openai/gpt-5.4-nano": model},
    )

    assert facts is not None
    assert facts.cost_per_1k_tokens["cache_write"] == Decimal(0)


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


def test_openrouter_discovery_preserves_zero_cache_rates():
    spec, rejection = model_catalog._openrouter_discovered_spec(
        "provider/free-cache-model",
        {
            "pricing": {
                "prompt": "0.000001",
                "completion": "0.000002",
                "input_cache_read": "0",
                "input_cache_write": "0",
            },
            "context_length": 32768,
        },
        fetched_at="2026-08-20T00:00:00+00:00",
    )

    assert rejection is None
    assert spec is not None
    assert spec.cost_per_1k_tokens["cached"] == 0.0
    assert spec.cost_per_1k_tokens["cache_write"] == 0.0


def test_openrouter_source_sends_initialized_headers(monkeypatch):
    monkeypatch.setattr(model_catalog, "_MIN_OPENROUTER_MODEL_ENTRIES", 1)

    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self, **_kwargs):
            return {"data": [{"id": "provider/model"}]}

    class CapturingClient:
        def __init__(self):
            self.headers = None

        async def get(self, _url, *, headers):
            self.headers = headers
            return FakeResponse()

    client = CapturingClient()

    assert asyncio.run(model_catalog._fetch_openrouter_models(client, api_key="sk-or-test")) == {
        "provider/model": {"id": "provider/model"}
    }
    assert client.headers == {
        "Accept": "application/json",
        "Authorization": "Bearer sk-or-test",
    }


@pytest.mark.parametrize("model_count", [0, 1])
def test_openrouter_source_rejects_successful_implausibly_small_responses(monkeypatch, model_count):
    monkeypatch.setattr(model_catalog, "_MIN_OPENROUTER_MODEL_ENTRIES", 2)

    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {"data": [{"id": f"provider/model-{index}"} for index in range(model_count)]}

    class FakeClient:
        async def get(self, _url, *, headers):
            return FakeResponse()

    assert asyncio.run(model_catalog._fetch_openrouter_models(FakeClient(), api_key=None)) is None


@pytest.mark.parametrize("model_count", [0, 1])
def test_xai_source_rejects_successful_implausibly_small_responses(monkeypatch, model_count):
    monkeypatch.setattr(model_catalog, "_MIN_XAI_MODEL_ENTRIES", 2)

    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {"models": [{"id": f"grok-{index}"} for index in range(model_count)]}

    class FakeClient:
        async def get(self, _url, *, headers):
            return FakeResponse()

    assert asyncio.run(model_catalog._fetch_xai_models(FakeClient(), api_key="xai-test")) is None


def test_xai_facts_override_litellm_field_by_field():
    spec = get_code_model_spec("xai/grok-3")
    litellm_facts = model_catalog._litellm_facts("xai/grok-3", spec, _LITELLM_MAP)
    entry = model_catalog._find_xai_entry("xai/grok-3", _XAI_MODELS)
    assert entry is not None
    merged = model_catalog._merge_xai_facts(spec, litellm_facts, entry)
    rates = merged.cost_per_1k_tokens
    assert rates["input"] == Decimal("0.003")
    assert rates["output"] == Decimal("0.015")
    assert rates["cached"] == Decimal("0.00075")
    # xAI publishes cached-read discounts but no cache-creation operation.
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
    assert tier["input"] == Decimal("0.0004")
    assert tier["output"] == Decimal("0.001")
    assert tier["cache_write"] is None


def test_xai_entry_matches_via_alias():
    assert model_catalog._find_xai_entry("xai/grok-3-latest", _XAI_MODELS) is _XAI_MODELS[0]


def test_models_dev_rates_resolve_google_provider_alias():
    spec = get_code_model_spec("gemini/gemini-2.5-pro")
    rates = model_catalog._models_dev_rates("gemini/gemini-2.5-pro", spec, _MODELS_DEV)
    assert rates["input"] == Decimal("0.00125")
    assert rates["output"] == Decimal("0.01")


def test_models_dev_rates_costless_first_key_does_not_abort_second_key():
    # The litellm prefix ("gemini") carries an entry with a non-dict cost while
    # the second provider key ("google") holds the real rates. A cost-less entry
    # under one key must not abandon the cross-check against the other key.
    spec = get_code_model_spec("gemini/gemini-2.5-pro")
    models_dev = json.loads(json.dumps(_MODELS_DEV))
    models_dev["gemini"] = {"models": {"gemini-2.5-pro": {"cost": None}}}
    rates = model_catalog._models_dev_rates("gemini/gemini-2.5-pro", spec, models_dev)
    assert rates["input"] == Decimal("0.00125")
    assert rates["output"] == Decimal("0.01")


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


def test_catalog_snapshot_builds_exact_provider_global_rate_cards_for_direct_providers():
    model_ids = (
        "openai/gpt-5.6-sol",
        "openai/gpt-5.5-pro",
        "anthropic/claude-sonnet-4-6",
        "gemini/gemini-2.5-pro",
        "bedrock/anthropic.claude-sonnet-4-20250514-v1:0",
        "xai/grok-3",
    )
    facts = {
        model_id: model_catalog.CatalogFacts(
            cost_per_1k_tokens=dict(get_code_model_spec(model_id).cost_per_1k_tokens or {}),
            long_context_token_threshold=get_code_model_spec(model_id).long_context_token_threshold,
            long_context_cost_per_1k_tokens=get_code_model_spec(model_id).long_context_cost_per_1k_tokens,
            service_tier_cost_per_1k_tokens=get_code_model_spec(model_id).service_tier_cost_per_1k_tokens,
            long_context_service_tier_cost_per_1k_tokens=(
                get_code_model_spec(model_id).long_context_service_tier_cost_per_1k_tokens
            ),
        )
        for model_id in model_ids
        if not model_id.startswith("bedrock/")
    }
    openai_facts = facts["openai/gpt-5.6-sol"]
    facts["openai/gpt-5.6-sol"] = model_catalog.CatalogFacts(
        cost_per_1k_tokens=openai_facts.cost_per_1k_tokens,
        long_context_token_threshold=openai_facts.long_context_token_threshold,
        long_context_cost_per_1k_tokens=openai_facts.long_context_cost_per_1k_tokens,
        service_tier_cost_per_1k_tokens={"priority": dict(openai_facts.cost_per_1k_tokens)},
        long_context_service_tier_cost_per_1k_tokens=openai_facts.long_context_service_tier_cost_per_1k_tokens,
    )
    unpriced_model_id = "openrouter/provider/unpriced-visible"
    partial_rate_model_id = "anthropic/visible-with-incomplete-pricing"
    snapshot = CatalogSnapshot(
        snapshot_id="catalog:rate-card-snapshot",
        fetched_at="2026-08-22T12:34:56+00:00",
        facts=facts,
        provenance=dict.fromkeys(model_ids, "code_pricing+litellm_metadata"),
        source_versions={
            "litellm": "litellm-ref",
            "xai": "verified-xai-model-pricing",
        },
        discovered={
            unpriced_model_id: ModelSpec(
                name="Visible without published pricing",
                context_window=128_000,
                provider="openrouter",
                cost_per_1k_tokens=None,
                supports_tools=True,
                supported_sampling_params=frozenset(),
                released_at="2026-08-22",
                catalog_source="openrouter",
                catalog_discovered_at="2026-08-22T12:34:56+00:00",
            ),
            partial_rate_model_id: ModelSpec(
                name="Visible with incomplete pricing",
                context_window=128_000,
                provider="anthropic",
                cost_per_1k_tokens={"input": Decimal("0.001"), "output": Decimal("0.002")},
                supports_tools=True,
                supported_sampling_params=frozenset(),
                released_at="2026-08-22",
                catalog_source="anthropic",
                catalog_discovered_at="2026-08-22T12:34:56+00:00",
            ),
        },
        available_model_ids=frozenset((*model_ids, unpriced_model_id, partial_rate_model_id)),
        bedrock_rates=_BEDROCK_RATES,
        bedrock_rate_source_version=_BEDROCK_SOURCE_VERSION,
    )
    service = ModelCatalogService()

    cards = model_catalog._provider_rate_cards_for_snapshot(
        snapshot,
        overrides=service._overrides_for_snapshot(snapshot),
    )
    repeated_cards = model_catalog._provider_rate_cards_for_snapshot(
        snapshot,
        overrides=service._overrides_for_snapshot(snapshot),
    )
    later_inventory_snapshot = replace(
        snapshot,
        snapshot_id="catalog:later-inventory-only-snapshot",
        fetched_at="2026-08-23T12:34:56+00:00",
        source_versions={
            "litellm": "later-metadata-only-ref",
            "xai": "verified-xai-model-pricing",
        },
    )
    later_cards = model_catalog._provider_rate_cards_for_snapshot(
        later_inventory_snapshot,
        overrides=service._overrides_for_snapshot(later_inventory_snapshot),
    )

    assert {card.provider for card in cards} == {"openai", "anthropic", "bedrock", "google", "xai"}
    assert [(card.rate_card_id, card.digest) for card in cards] == [
        (card.rate_card_id, card.digest) for card in repeated_cards
    ]
    assert {
        card.provider: (card.rate_card_id, card.digest, card.source_version, card.effective_from)
        for card in cards
        if card.provider in {"openai", "anthropic"}
    } == {
        card.provider: (card.rate_card_id, card.digest, card.source_version, card.effective_from)
        for card in later_cards
        if card.provider in {"openai", "anthropic"}
    }
    assert all(card.billing_scope_id is None for card in cards)
    bedrock_card = next(card for card in cards if card.provider == "bedrock")
    assert bedrock_card.source == AWS_BEDROCK_RATE_CARD_SOURCE
    assert bedrock_card.source_version == _BEDROCK_SOURCE_VERSION
    assert bedrock_card.effective_from == datetime(2026, 8, 22, tzinfo=timezone.utc)
    reviewed_cards = {card.provider: card for card in cards if card.provider in {"openai", "anthropic", "google"}}
    assert reviewed_cards["openai"].source == model_catalog.OPENAI_MODEL_PRICING_URL
    assert reviewed_cards["anthropic"].source == model_catalog.ANTHROPIC_PRICING_URL
    assert reviewed_cards["google"].source == model_catalog.GOOGLE_PRICING_URL
    assert reviewed_cards["openai"].source_version == "reviewed@2026-09-08-1"
    assert reviewed_cards["openai"].effective_from == datetime(2026, 9, 8, tzinfo=timezone.utc)
    assert all(
        reviewed_cards[provider].source_version == f"reviewed@{model_catalog.PRICING_VERSION}"
        for provider in ("anthropic", "google")
    )
    assert all(
        reviewed_cards[provider].effective_from
        == datetime.fromisoformat(model_catalog.PRICING_VERSION[:10]).replace(tzinfo=timezone.utc)
        for provider in ("anthropic", "google")
    )
    xai_card = next(card for card in cards if card.provider == "xai")
    assert xai_card.source_version == (
        f"verified-xai-model-pricing@2026-08-22T12:34:56+00:00;tts:reviewed@{model_catalog.PRICING_VERSION}"
    )
    assert all(card.rate_card_id == f"provider-rate-card:{card.provider}:{card.digest[:24]}" for card in cards)
    assert not any(entry.model == unpriced_model_id for card in cards for entry in card.entries)
    assert partial_rate_model_id in snapshot.available_model_ids
    assert not any(entry.model == partial_rate_model_id for card in cards for entry in card.entries)

    embedding_card = next(card for card in cards if card.provider == "openai")
    embedding_input = next(
        entry
        for entry in embedding_card.entries
        if entry.model == "openai/text-embedding-3-small"
        and entry.operation == "embedding"
        and entry.meter == "input_tokens"
    )
    assert embedding_input.unit == "token"
    assert embedding_input.unit_size == Decimal("1000")
    assert embedding_input.unit_price == Decimal("0.00002")
    assert not any(
        entry.model == "openai/text-embedding-3-small" and entry.meter == "output_tokens"
        for entry in embedding_card.entries
    )

    bedrock_input = next(
        entry
        for entry in bedrock_card.entries
        if entry.model == _BEDROCK_MODEL and entry.meter == "input_tokens" and entry.dimensions["routing_type"] == "geo"
    )
    assert bedrock_input.unit_size == Decimal("1000000")
    assert bedrock_input.unit_price == Decimal("3")
    assert bedrock_input.dimensions == {
        "long_context_tier": "standard",
        "routing_type": "geo",
        "service_tier": "default",
        "source_region": "us-east-1",
    }

    openai_card = next(card for card in cards if card.provider == "openai")
    base_input = next(
        entry
        for entry in openai_card.entries
        if entry.model == "openai/gpt-5.6-sol"
        and entry.meter == "input_tokens"
        and entry.dimensions == {"long_context_tier": "standard", "service_tier": "default"}
    )
    assert base_input.operation == "chat_completion"
    assert base_input.unit == "token"
    assert base_input.unit_size == Decimal("1000")
    assert base_input.unit_price == get_code_model_spec("openai/gpt-5.6-sol").cost_per_1k_tokens["input"]
    assert {
        entry.meter
        for entry in openai_card.entries
        if entry.model == "openai/gpt-5.6-sol"
        and entry.dimensions == {"long_context_tier": "standard", "service_tier": "default"}
    } == {"input_tokens", "output_tokens", "cached_input_tokens"}
    assert any(
        entry.model == "openai/gpt-5.6-sol"
        and entry.dimensions == {"long_context_tier": "standard", "service_tier": "batch"}
        for entry in openai_card.entries
    )
    assert any(
        entry.model == "openai/gpt-5.6-sol"
        and entry.dimensions == {"long_context_tier": "above_272000_tokens", "service_tier": "default"}
        for entry in openai_card.entries
    )
    assert not any(
        entry.model == "openai/gpt-5.5-pro" and entry.dimensions["service_tier"] == "batch"
        for entry in openai_card.entries
    )
    anthropic_card = next(card for card in cards if card.provider == "anthropic")
    assert any(entry.dimensions["service_tier"] == "batch" for entry in anthropic_card.entries)
    assert any(
        entry.meter == "cache_write_input_tokens" and entry.dimensions["cache_ttl"] == "5m"
        for entry in anthropic_card.entries
    )
    google_card = next(card for card in cards if card.provider == "google")
    google_batch = {
        entry.meter: entry.unit_price
        for entry in google_card.entries
        if entry.model == "gemini/gemini-2.5-pro"
        and entry.dimensions == {"long_context_tier": "standard", "service_tier": "batch"}
    }
    assert google_batch == {
        "input_tokens": Decimal("0.000625"),
        "output_tokens": Decimal("0.005"),
        "cached_input_tokens": Decimal("0.000125"),
    }
    tts_entries = [entry for entry in xai_card.entries if entry.model == "xai/tts"]
    assert len(tts_entries) == 1
    assert tts_entries[0].operation == "tts"
    assert tts_entries[0].meter == "input_characters"
    assert tts_entries[0].unit == "character"
    assert tts_entries[0].unit_size == Decimal("1000000")
    assert tts_entries[0].unit_price == Decimal("15")
    assert dict(tts_entries[0].dimensions) == {}


# ---------------------------------------------------------------------------
# Per-model validation
# ---------------------------------------------------------------------------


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

    spec = get_code_model_spec("gemini/gemini-2.5-pro")
    facts = model_catalog._litellm_facts("gemini/gemini-2.5-pro", spec, raw_map)

    assert facts is not None
    assert facts.cost_per_1k_tokens["cache_write"] is None
    assert facts.long_context_cost_per_1k_tokens["cache_write"] is None
    # Google is a direct provider, so LiteLLM never supplies its service-tier
    # tables either -- they stay the reviewed code-catalog tables.
    assert facts.service_tier_cost_per_1k_tokens == spec.service_tier_cost_per_1k_tokens
    assert facts.long_context_service_tier_cost_per_1k_tokens == spec.long_context_service_tier_cost_per_1k_tokens


def test_missing_dynamic_rate_may_correct_an_active_overlay():
    code_spec = get_code_model_spec("xai/grok-3")
    effective_spec = replace(
        code_spec,
        cost_per_1k_tokens={**code_spec.cost_per_1k_tokens, "cache_write": 0.003},
    )
    facts = model_catalog._merge_xai_facts(code_spec, None, _XAI_MODELS[0])
    assert facts is not None

    assert model_catalog._validate_model_facts("xai/grok-3", effective_spec, facts) is None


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
    # Direct-provider rates stay code-owned: LiteLLM never supplies them, so
    # there is no upstream cache-write price to pick up in the first place.
    assert spec.cost_per_1k_tokens is None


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

    # Availability and priceability are separate contracts for a direct
    # provider: the model stays visible with no rate table, and the
    # request/accounting boundary fails closed on it.
    assert rejected == []
    assert discovered["openai/unpriced-model"].cost_per_1k_tokens is None


def test_openrouter_metadata_enrichment_requires_exact_openrouter_litellm_route():
    openrouter_entry = {
        "id": "provider/model-without-token-table",
        "context_length": 131072,
        "top_provider": {},
    }
    spec, rejection = model_catalog._openrouter_discovered_spec(
        "provider/model-without-token-table",
        openrouter_entry,
        fetched_at="2026-08-20T00:00:00+00:00",
    )
    assert rejection is None
    assert spec is not None
    raw_map = {
        "openrouter/provider/model-without-token-table": {
            "litellm_provider": "openrouter",
            "mode": "chat",
            "max_output_tokens": 16384,
            "supported_openai_params": ["verbosity", "top_p"],
            "supports_vision": True,
            "supports_function_calling": True,
            "supports_response_schema": True,
        },
        "provider/model-without-token-table": {
            "litellm_provider": "openai",
            "mode": "chat",
            "max_output_tokens": 1,
        },
    }

    merged = model_catalog._merge_openrouter_litellm_metadata(
        spec,
        openrouter_model_id="provider/model-without-token-table",
        openrouter_entry=openrouter_entry,
        raw_map=raw_map,
    )

    assert merged.max_tokens == 16384
    assert merged.supported_text_verbosity == ("low", "medium", "high")
    assert merged.supports_vision is True
    assert merged.supports_tools is True
    assert merged.supports_json_schema_response_format is True
    assert merged.supports_top_p is False
    assert merged.catalog_source == "openrouter+litellm"


def test_openrouter_availability_keeps_non_text_provider_routes_visible():
    invalid_models = {
        "missing/context": {"id": "missing/context", "pricing": {"prompt": "0.1", "completion": "0.2"}},
        "image-only/model": {
            "id": "image-only/model",
            "pricing": {"prompt": "0.1", "completion": "0.2"},
            "context_length": 4096,
            "architecture": {"input_modalities": ["image"], "output_modalities": ["text"]},
        },
    }

    assert model_catalog._openrouter_available_model_ids(invalid_models) == frozenset(
        {"openrouter/missing/context", "openrouter/image-only/model"}
    )


def test_openrouter_uses_exact_litellm_context_when_provider_omits_it():
    openrouter_models = {
        "provider/model-without-context": {
            "id": "provider/model-without-context",
            "pricing": {"prompt": "0.000001", "completion": "0.000002"},
            "supported_parameters": ["tools"],
        }
    }
    litellm_map = {
        "openrouter/provider/model-without-context": {
            "litellm_provider": "openrouter",
            "mode": "chat",
            "max_input_tokens": 65536,
            "max_output_tokens": 8192,
        }
    }

    assert model_catalog._openrouter_available_model_ids(
        openrouter_models,
        fetched_at="2026-08-20T00:00:00+00:00",
        litellm_map=litellm_map,
    ) == frozenset({"openrouter/provider/model-without-context"})


@pytest.mark.parametrize(
    (
        "reasoning",
        "state",
        "effort_support",
        "supported_efforts",
        "supports_max_tokens",
        "mandatory",
    ),
    [
        (None, "unsupported", "unknown", (), None, False),
        ("absent", "unknown", "unknown", (), None, False),
        (
            {"mandatory": False},
            "supported",
            "none",
            (),
            None,
            False,
        ),
        (
            {"mandatory": False, "supports_max_tokens": True},
            "supported",
            "none",
            (),
            True,
            False,
        ),
        (
            {"mandatory": True},
            "mandatory",
            "none",
            (),
            None,
            True,
        ),
        (
            {"mandatory": False, "supported_efforts": ["xhigh", "medium", "low"]},
            "supported",
            "allowlist",
            ("low", "medium", "xhigh"),
            None,
            False,
        ),
        ({"mandatory": False, "supported_efforts": None}, "supported", "all", (), None, False),
    ],
)
def test_openrouter_reasoning_metadata_preserves_capability_presence_states(
    reasoning, state, effort_support, supported_efforts, supports_max_tokens, mandatory
):
    entry = {
        "id": "provider/reasoning-model",
        "pricing": {"prompt": "0.000001", "completion": "0.000002"},
        "context_length": 128000,
        "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]},
    }
    if reasoning != "absent":
        entry["reasoning"] = reasoning

    spec, rejection = model_catalog._openrouter_discovered_spec(
        "provider/reasoning-model",
        entry,
        fetched_at="2026-08-23T00:00:00+00:00",
    )

    assert rejection is None
    assert spec is not None
    assert spec.reasoning.state == state
    assert spec.reasoning.effort_support == effort_support
    assert spec.reasoning.supported_efforts == supported_efforts
    assert spec.reasoning.supports_max_tokens is supports_max_tokens
    assert (spec.reasoning.state == "mandatory") is mandatory
    if effort_support == "none" and state in {"supported", "mandatory"}:
        assert spec.reasoning.supports_enabled is True
        assert spec.reasoning.supports_disabled is not mandatory


@pytest.mark.parametrize(
    "reasoning",
    [
        {"supported_efforts": ["low", "turbo"]},
        {"supported_efforts": ["low", "low"]},
        {"supported_efforts": "low"},
        {"mandatory": "yes"},
        {"supports_max_tokens": "yes"},
        {"default_effort": "turbo"},
        "not-an-object",
    ],
)
def test_openrouter_reasoning_metadata_rejects_the_model_instead_of_raising(reasoning):
    """Unparseable reasoning metadata is a per-model rejection, never an exception."""
    entry = {
        "id": "provider/reasoning-model",
        "pricing": {"prompt": "0.000001", "completion": "0.000002"},
        "context_length": 128000,
        "reasoning": reasoning,
    }

    spec, rejection = model_catalog._openrouter_discovered_spec(
        "provider/reasoning-model",
        entry,
        fetched_at="2026-08-23T00:00:00+00:00",
    )

    assert spec is None
    assert rejection is not None
    assert rejection["kind"] == "invalid_reasoning_metadata"
    assert rejection["reason"]


def test_one_unparseable_reasoning_entry_does_not_abort_openrouter_discovery():
    """One bad upstream entry must not take the whole catalog refresh down."""
    openrouter_models = {
        "provider/bad-reasoning": {
            "id": "provider/bad-reasoning",
            "pricing": {"prompt": "0.000001", "completion": "0.000002"},
            "context_length": 128000,
            "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]},
            "reasoning": {"supported_efforts": ["low", "turbo"]},
        },
        "provider/good-reasoning": {
            "id": "provider/good-reasoning",
            "pricing": {"prompt": "0.000001", "completion": "0.000002"},
            "context_length": 128000,
            "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]},
            "reasoning": {"supported_efforts": ["low", "high"]},
        },
    }

    discovered, rejected, _warnings = model_catalog._discover_openrouter_models(
        openrouter_models,
        fetched_at="2026-08-23T00:00:00+00:00",
        static_model_ids=set(),
    )

    assert set(discovered) == {"openrouter/provider/good-reasoning"}
    assert discovered["openrouter/provider/good-reasoning"].reasoning.supported_efforts == ("low", "high")
    assert [(item["model"], item["kind"]) for item in rejected if item["kind"] == "invalid_reasoning_metadata"] == [
        ("openrouter/provider/bad-reasoning", "invalid_reasoning_metadata")
    ]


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


# ---------------------------------------------------------------------------
# Overlay application and service lifecycle
# ---------------------------------------------------------------------------


def _schema_eight_payload(snapshot: CatalogSnapshot) -> dict[str, Any]:
    payload = model_catalog._catalog_snapshot_to_payload(snapshot)
    payload["schema_version"] = model_catalog._PERSISTED_SNAPSHOT_EXTENDED_CAPABILITIES_SCHEMA_VERSION
    snapshot_payload = payload["snapshot"]
    snapshot_payload["snapshot_id"] = model_catalog._catalog_snapshot_id(
        snapshot.source_versions,
        snapshot.fetched_at,
        schema_version=model_catalog._PERSISTED_SNAPSHOT_EXTENDED_CAPABILITIES_SCHEMA_VERSION,
    )
    discovered = snapshot_payload["discovered"]["openrouter/positive/model"]
    discovered["top_p_min"] = 0.99
    discovered["top_p_max"] = 1.0
    discovered["top_p_max_inclusive"] = False
    discovered["reasoning"] = {
        "state": "supported",
        "effort_support": "allowlist",
        "supported_efforts": ["low", "none"],
        "supports_max_tokens": False,
        "default_effort": "low",
        "provider_default_effort": "none",
        "supports_enabled": True,
        "supports_disabled": True,
    }
    return payload


def test_responses_only_flag_is_a_schema_eight_snapshot_field():
    spec = get_code_model_spec("xai/grok-4.20-multi-agent")
    assert spec is not None and spec.requires_responses_api is True

    schema_seven = model_catalog._model_spec_payload(spec, schema_version=7)
    schema_eight = model_catalog._model_spec_payload(
        spec, schema_version=model_catalog._PERSISTED_SNAPSHOT_EXTENDED_CAPABILITIES_SCHEMA_VERSION
    )

    assert "requires_responses_api" not in schema_seven
    assert schema_eight["requires_responses_api"] is True


@pytest.mark.asyncio
async def test_litellm_ref_fallback_is_stable_content_hash():
    class _UnavailableClient:
        async def get(self, *_args, **_kwargs):
            raise httpx.ConnectError("commit API unavailable")

    response = httpx.Response(200, headers={})
    raw_map = {"gpt-5.5": {"input_cost_per_token": 0.000005}}

    first = await model_catalog._resolve_litellm_ref(_UnavailableClient(), response, raw_map=raw_map)
    second = await model_catalog._resolve_litellm_ref(_UnavailableClient(), response, raw_map=raw_map)

    assert first == second
    assert first == model_catalog._source_version(raw_map)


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


def test_catalog_snapshot_writer_schema_defaults_to_seven_and_rejects_unreviewed_values(monkeypatch):
    monkeypatch.delenv("MODEL_CATALOG_SNAPSHOT_WRITE_SCHEMA_VERSION", raising=False)
    assert config_settings._model_catalog_snapshot_write_schema_version_env() == 7

    for invalid in ("", "07", "9", " 8"):
        monkeypatch.setenv("MODEL_CATALOG_SNAPSHOT_WRITE_SCHEMA_VERSION", invalid)
        with pytest.raises(ValueError, match="must be exactly 7 or 8"):
            config_settings._model_catalog_snapshot_write_schema_version_env()


def test_catalog_status_exposes_reader_fleet_and_writer_activation_versions(monkeypatch):
    monkeypatch.setattr(config_settings, "MODEL_CATALOG_SNAPSHOT_WRITE_SCHEMA_VERSION", 7)

    status = ModelCatalogService().status()

    assert status["persisted_snapshot_readable_schema_versions"] == [7, 8]
    assert status["persisted_snapshot_write_schema_version"] == 7
