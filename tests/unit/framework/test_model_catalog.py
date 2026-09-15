"""Unit tests for the refreshable model-catalog overlay.

Fixture data is real: the LiteLLM map excerpt is copied verbatim from the
installed ``litellm`` package's pricing map for allowlisted models, and the
xAI / models.dev fixtures follow those APIs' documented response shapes with
the providers' real published prices. No live network.
"""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import litellm
import pytest

from config import settings as config_settings
from framework.billing.bedrock_price_list import (
    AWS_BEDROCK_RATE_CARD_SOURCE,
    BedrockImportedRate,
    BedrockPriceListSnapshot,
)
from framework.billing.pricing import compute_cost
import framework.llm.model_catalog as model_catalog
from framework.llm.model_catalog import (
    CatalogSnapshot,
    ModelCatalogDisabledError,
    ModelCatalogRefreshError,
    ModelCatalogService,
    ModelCatalogSnapshotLoadError,
)
from framework.llm.model_registry import (
    ModelSpec,
    ReasoningCapabilities,
    SupportedModelId,
    clear_spec_overrides,
    get_active_catalog_snapshot_id,
    get_agentflow_model_catalog_ids,
    get_canonical_model_id,
    get_catalog_model_ids,
    get_code_model_spec,
    get_known_model_ids,
    get_model_access_catalog_ids,
    get_model_spec,
    get_supported_model_ids,
    is_agentflow_model_catalog_id,
    is_supported_model,
    normalize_supported_model_id,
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
    from framework.billing import provider_rate_cards

    async def persist_rate_card(_card):
        return None

    monkeypatch.setattr(config_settings, "MODEL_CATALOG_SNAPSHOT_PATH", str(tmp_path / "model_catalog_snapshot.json"))
    monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "")
    monkeypatch.setattr(model_catalog, "_fetch_direct_provider_inventories", lambda **_keys: {})
    monkeypatch.setattr(provider_rate_cards, "insert_provider_rate_card", persist_rate_card)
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


def test_catalog_refresh_does_not_resolve_unconfigured_credentials_and_keeps_public_sources(monkeypatch):
    _patch_sources(monkeypatch, models_dev=_MODELS_DEV)
    monkeypatch.setattr(config_settings, "AGENTFLOW_PLATFORM_CATALOG_CREDENTIAL_PROVIDERS", frozenset())
    resolve_key = AsyncMock(side_effect=AssertionError("unconfigured provider credential resolved"))
    fetch_xai = AsyncMock(side_effect=AssertionError("unconfigured xAI inventory fetched"))
    fetch_direct_provider_inventories = Mock(
        side_effect=AssertionError("unconfigured direct-provider inventory fetched")
    )
    received_openrouter_key: list[str | None] = []

    async def fetch_openrouter(_client, *, api_key: str | None):
        received_openrouter_key.append(api_key)
        return _OPENROUTER_MODELS

    monkeypatch.setattr(model_catalog, "resolve_platform_provider_api_key", resolve_key)
    monkeypatch.setattr(model_catalog, "_fetch_xai_models", fetch_xai)
    monkeypatch.setattr(model_catalog, "_fetch_openrouter_models", fetch_openrouter)
    monkeypatch.setattr(model_catalog, "_fetch_direct_provider_inventories", fetch_direct_provider_inventories)

    snapshot = _refresh(ModelCatalogService())

    resolve_key.assert_not_awaited()
    fetch_xai.assert_not_awaited()
    fetch_direct_provider_inventories.assert_not_called()
    assert received_openrouter_key == [None]
    assert snapshot.source_versions["litellm"] != "unavailable"
    assert snapshot.source_versions["aws_bedrock_price_list"] == _BEDROCK_SOURCE_VERSION
    assert snapshot.source_versions["openrouter"] != "unavailable"
    assert snapshot.source_versions["models_dev"] != "unavailable"


def test_catalog_refresh_resolves_and_fetches_only_opted_in_authenticated_inventory(monkeypatch):
    _patch_sources(monkeypatch)
    monkeypatch.setattr(config_settings, "AGENTFLOW_PLATFORM_CATALOG_CREDENTIAL_PROVIDERS", frozenset({"openai"}))
    resolved_providers: list[str] = []
    secret_managers: list[object] = []
    received_keys: dict[str, str | None] = {}

    async def resolve_key(provider: str, *, secrets_manager) -> str:
        resolved_providers.append(provider)
        secret_managers.append(secrets_manager)
        return "secret-openai"

    fetch_xai = AsyncMock(side_effect=AssertionError("unconfigured xAI inventory fetched"))

    async def fetch_openrouter(_client, *, api_key: str | None):
        received_keys["openrouter"] = api_key
        return _OPENROUTER_MODELS

    def fetch_direct_provider_inventories(
        *,
        openai_api_key: str | None,
        anthropic_api_key: str | None,
        gemini_api_key: str | None,
    ):
        received_keys.update(
            {
                "openai": openai_api_key,
                "anthropic": anthropic_api_key,
                "google": gemini_api_key,
            }
        )
        return {}

    monkeypatch.setattr(model_catalog, "resolve_platform_provider_api_key", resolve_key)
    monkeypatch.setattr(model_catalog, "_fetch_xai_models", fetch_xai)
    monkeypatch.setattr(model_catalog, "_fetch_openrouter_models", fetch_openrouter)
    monkeypatch.setattr(model_catalog, "_fetch_direct_provider_inventories", fetch_direct_provider_inventories)

    _refresh(ModelCatalogService())

    assert resolved_providers == ["openai"]
    assert secret_managers == [secret_managers[0]]
    fetch_xai.assert_not_awaited()
    assert received_keys == {
        "openai": "secret-openai",
        "anthropic": None,
        "google": None,
        "openrouter": None,
    }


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


def test_litellm_deprecation_does_not_retire_code_owned_direct_provider_model(monkeypatch):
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
    assert model_id in snapshot.available_model_ids
    assert "anthropic/claude-sonnet-4" not in snapshot.available_model_ids
    assert model_id in get_agentflow_model_catalog_ids()
    assert "anthropic/claude-sonnet-4" not in get_agentflow_model_catalog_ids()
    assert is_agentflow_model_catalog_id(model_id) is True
    payload = json.loads(Path(config_settings.MODEL_CATALOG_SNAPSHOT_PATH).read_text(encoding="utf-8"))
    assert model_id in payload["snapshot"]["available_model_ids"]

    clear_spec_overrides()
    restored = ModelCatalogService()
    assert restored.load_persisted_snapshot() is True
    assert model_id in get_agentflow_model_catalog_ids()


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
    facts = model_catalog._litellm_facts(
        "gemini/gemini-2.5-pro", get_code_model_spec("gemini/gemini-2.5-pro"), _LITELLM_MAP
    )
    assert facts is not None
    assert facts.long_context_service_tier_cost_per_1k_tokens is None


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


def test_first_party_inventory_owns_direct_provider_existence_without_inventing_prices(monkeypatch):
    new_model_id = "openai/gpt-new-first-party"
    _patch_sources(
        monkeypatch,
        direct_inventories={"openai": _openai_inventory("gpt-5.5", "gpt-new-first-party")},
    )

    snapshot = _refresh(ModelCatalogService())

    assert "openai/gpt-5.5" in snapshot.available_model_ids
    assert "openai/gpt-5.4" not in snapshot.available_model_ids
    assert snapshot.provenance["openai/gpt-5.5"] == "code_pricing+openai_inventory"
    assert new_model_id in snapshot.available_model_ids
    assert snapshot.discovered[new_model_id].catalog_source == "openai_inventory"
    assert snapshot.discovered[new_model_id].cost_per_1k_tokens is None
    assert snapshot.source_versions["openai_inventory"] != "unavailable"


def test_failed_first_party_inventory_retains_the_committed_provider_partition(monkeypatch):
    service = ModelCatalogService()
    new_model_id = "openai/gpt-new-first-party"
    _patch_sources(
        monkeypatch,
        direct_inventories={"openai": _openai_inventory("gpt-5.5", "gpt-new-first-party")},
    )
    first = _refresh(service)

    _patch_sources(
        monkeypatch,
        direct_inventories={
            "openai": model_catalog.ProviderCatalogSourceFailure(
                source="openai",
                error_type="TimeoutError",
                error="provider timed out",
                pages_fetched=1,
            )
        },
    )
    second = _refresh(service)

    assert new_model_id in second.available_model_ids
    assert second.discovered[new_model_id] == first.discovered[new_model_id]
    assert second.source_versions["openai_inventory"] == first.source_versions["openai_inventory"]
    assert any(warning["source"] == "openai" and warning["kind"] == "source_unavailable" for warning in second.warnings)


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


def test_xai_first_party_catalog_discovers_model_missing_from_static_registry(monkeypatch):
    model_id = "grok-new-first-party"
    raw_map = {
        **_LITELLM_MAP,
        model_id: {
            "litellm_provider": "xai",
            "mode": "chat",
            "max_input_tokens": 262144,
            "max_output_tokens": 32768,
            "supports_function_calling": True,
            "supports_reasoning": True,
            "supported_openai_params": ["temperature", "top_p"],
            "input_cost_per_token": 999,
            "output_cost_per_token": 999,
        },
    }
    xai_models = [
        {
            "id": model_id,
            "created": 1787270400,
            "input_modalities": ["text", "image"],
            "prompt_text_token_price": 2000,
            "cached_prompt_text_token_price": 500,
            "completion_text_token_price": 5000,
        }
    ]
    _patch_sources(monkeypatch, raw_map=raw_map, xai=xai_models)

    snapshot = _refresh(ModelCatalogService())
    canonical_id = f"xai/{model_id}"

    assert snapshot.discovered[canonical_id].catalog_source == "xai"
    assert snapshot.discovered[canonical_id].cost_per_1k_tokens == {
        "input": Decimal("0.0002"),
        "output": Decimal("0.0005"),
        "cached": Decimal("0.00005"),
        "cache_write": None,
    }
    assert snapshot.discovered[canonical_id].supported_sampling_params == frozenset({"temperature", "top_p"})
    assert canonical_id in get_model_access_catalog_ids()
    assert canonical_id in get_agentflow_model_catalog_ids()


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
    first = _refresh(service)
    assert get_active_catalog_snapshot_id() == first.snapshot_id

    async def broken_fetch(client):
        raise httpx.ConnectTimeout("raw.githubusercontent.com timed out")

    monkeypatch.setattr(model_catalog, "_fetch_litellm_map", broken_fetch)
    with pytest.raises(ModelCatalogRefreshError):
        _refresh(service)
    assert service.active_snapshot_id == first.snapshot_id
    assert get_active_catalog_snapshot_id() == first.snapshot_id
    assert get_model_spec("openai/gpt-5.5").max_tokens == 128000
    assert "openai/gpt-5.5" in get_agentflow_model_catalog_ids()


def test_aged_snapshot_alerts_instead_of_withdrawing_models(monkeypatch):
    """An overdue refresh pages operators; it must never empty the catalog."""
    _patch_sources(monkeypatch, ref="aged-snapshot", xai=_XAI_MODELS)
    service = ModelCatalogService()
    snapshot = _refresh(service)
    monkeypatch.setattr(config_settings, "MODEL_CATALOG_REFRESH_INTERVAL_SECONDS", 60)

    assert service.check_snapshot_age() is not None

    metrics: list[str] = []
    alerts: list[str | None] = []
    monkeypatch.setattr(model_catalog, "safe_increment", lambda name, **_kwargs: metrics.append(name))
    monkeypatch.setattr(
        model_catalog.logger,
        "error",
        lambda *_args, **kwargs: alerts.append(kwargs.get("event")),
    )
    assert service.check_snapshot_age() is not None
    assert metrics == []
    assert alerts == []

    aged_at = (datetime.now(timezone.utc) - timedelta(hours=6)).isoformat()
    service._active = replace(snapshot, fetched_at=aged_at)

    age_seconds = service.check_snapshot_age()

    assert age_seconds is not None and age_seconds > 120
    assert metrics == ["model_catalog.snapshot_age_exceeded"]
    assert alerts == ["model_catalog.snapshot_age_exceeded"]
    assert "openai/gpt-5.5" in service._active.available_model_ids
    assert get_agentflow_model_catalog_ids()


@pytest.mark.asyncio
async def test_reviewed_provider_cards_commit_without_any_vendor_page_fetch(monkeypatch):
    """Reviewed cards are code-owned literals: no request-path fetch can withdraw them."""
    from framework.llm import model_catalog_store

    _patch_sources(monkeypatch, ref="reviewed-cards", xai=_XAI_MODELS)
    monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "postgresql+asyncpg://catalog/catalog")
    committed_cards = ()

    async def commit(payload, *, expected_revision, provider_rate_cards):
        nonlocal committed_cards
        committed_cards = provider_rate_cards
        return model_catalog_store.CatalogCommitResult(
            True,
            model_catalog_store.CatalogStoreState(dict(payload), 1, datetime.now(timezone.utc)),
        )

    monkeypatch.setattr(model_catalog_store, "commit_model_catalog_snapshot", commit)
    monkeypatch.setattr(model_catalog_store, "model_catalog_refresh_lease", _acquired_catalog_refresh_lease)

    service = ModelCatalogService()
    snapshot = await service.refresh()

    assert "openai/gpt-5.5" in snapshot.available_model_ids
    assert not [key for key in snapshot.source_versions if key.endswith("_pricing")]
    assert service.status()["snapshot_stale"] is False
    assert {"openai", "anthropic", "google"} <= {card.provider for card in committed_cards}
    assert {card.source_version for card in committed_cards if card.provider in {"openai", "anthropic", "google"}} == {
        f"reviewed@{model_catalog.PRICING_VERSION}",
        "reviewed@2026-09-08-1",
    }


def test_openrouter_outage_carries_its_partition_without_blocking_other_providers(monkeypatch):
    """OpenRouter is one source, not a global gate: its outage must not withdraw other providers."""
    _patch_sources(
        monkeypatch,
        ref="firstref00001",
        xai=_XAI_MODELS,
        openrouter={**_OPENROUTER_MODELS, **_OPENROUTER_LAGUNA_MODELS},
    )
    service = ModelCatalogService()
    first = _refresh(service)
    first_openrouter_ids = {model_id for model_id in first.available_model_ids if model_id.startswith("openrouter/")}
    assert first_openrouter_ids

    _patch_sources(monkeypatch, ref="secondref00002", xai=_XAI_MODELS, openrouter=None)
    second = _refresh(service)

    assert second.snapshot_id != first.snapshot_id
    assert service._active is second
    assert second.source_versions["litellm"] == "secondref00002"
    assert "openai/gpt-5.5" in second.available_model_ids
    assert {model_id for model_id in second.available_model_ids if model_id.startswith("openrouter/")} == (
        first_openrouter_ids
    )
    assert second.source_versions["openrouter"] == first.source_versions["openrouter"]
    carried = next(warning for warning in second.warnings if warning["model"] == "openrouter/*")
    assert carried["kind"] == "source_unavailable"
    assert carried["source"] == "openrouter"


@pytest.mark.parametrize("failure_shape", ["truncated", "schema_drift"])
def test_implausible_openrouter_materialized_partition_keeps_whole_snapshot(monkeypatch, failure_shape):
    complete = {
        f"provider/model-{index}": {
            "id": f"provider/model-{index}",
            "pricing": {"prompt": "0.000001", "completion": "0.000002"},
            "context_length": 65536,
            "supported_parameters": ["tools"],
        }
        for index in range(10)
    }
    _patch_sources(monkeypatch, ref="openrouter-complete", openrouter=complete)
    service = ModelCatalogService()
    first = _refresh(service)
    if failure_shape == "truncated":
        candidate = dict(list(complete.items())[:2])
    else:
        candidate = {
            model_id: {
                **entry,
                "architecture": {"input_modalities": ["image"], "output_modalities": ["image"]},
            }
            for model_id, entry in complete.items()
        }
    _patch_sources(monkeypatch, ref=f"openrouter-{failure_shape}", openrouter=candidate)

    second = _refresh(service)

    assert second.snapshot_id != first.snapshot_id
    assert {model_id for model_id in second.available_model_ids if model_id.startswith("openrouter/")} == {
        model_id for model_id in first.available_model_ids if model_id.startswith("openrouter/")
    }
    assert second.source_versions["openrouter"] == first.source_versions["openrouter"]
    carried = next(warning for warning in second.warnings if warning["model"] == "openrouter/*")
    assert carried["kind"] == "source_unavailable"


@pytest.mark.parametrize("failure_shape", ["truncated", "schema_drift"])
def test_implausible_xai_materialized_partition_retains_last_known_good(monkeypatch, failure_shape):
    _patch_sources(monkeypatch, ref="xai-complete", xai=_XAI_MODELS)
    service = ModelCatalogService()
    first = _refresh(service)
    first_ids = {model_id for model_id in first.available_model_ids if model_id.startswith("xai/")}

    candidate = _XAI_MODELS[:1] if failure_shape == "truncated" else [{"model": model["id"]} for model in _XAI_MODELS]
    _patch_sources(monkeypatch, ref=f"xai-{failure_shape}", xai=candidate)

    second = _refresh(service)

    assert {model_id for model_id in second.available_model_ids if model_id.startswith("xai/")} == first_ids
    assert second.source_versions["xai"] == "unavailable"


def test_openrouter_cold_start_outage_still_publishes_every_other_provider(monkeypatch):
    """With no committed partition to carry, OpenRouter is simply absent — not everything else."""
    _patch_sources(monkeypatch, openrouter=None, xai=_XAI_MODELS)

    snapshot = _refresh(ModelCatalogService())

    assert not [model_id for model_id in snapshot.discovered if model_id.startswith("openrouter/")]
    assert "openai/gpt-5.5" in snapshot.available_model_ids
    assert "xai/grok-3" in snapshot.available_model_ids
    assert snapshot.source_versions["openrouter"] == "unavailable"
    assert get_agentflow_model_catalog_ids()


def test_bedrock_price_source_outage_disables_only_bedrock_pricing(monkeypatch):
    _patch_sources(monkeypatch, ref="bedrock-first", xai=_XAI_MODELS)
    service = ModelCatalogService()
    first = _refresh(service)

    async def unavailable_bedrock_pricing(_client):
        raise model_catalog.BedrockPriceListError("AWS offer file unavailable")

    _patch_sources(monkeypatch, ref="bedrock-second", xai=_XAI_MODELS)
    monkeypatch.setattr(model_catalog, "fetch_bedrock_price_list", unavailable_bedrock_pricing)

    second = _refresh(service)

    assert second.snapshot_id != first.snapshot_id
    assert {model_id for model_id in second.available_model_ids if model_id.startswith("bedrock/")} == {
        model_id for model_id in first.available_model_ids if model_id.startswith("bedrock/")
    }
    assert second.source_versions["aws_bedrock_price_list"] == "unavailable"
    assert second.bedrock_rates == ()


def test_persistence_failure_does_not_activate_new_catalog(monkeypatch):
    _patch_sources(monkeypatch, ref="firstref00001")
    service = ModelCatalogService()
    first = _refresh(service)
    _patch_sources(monkeypatch, ref="secondref00002")
    monkeypatch.setattr(service, "_persist_snapshot", lambda _snapshot: False)

    with pytest.raises(ModelCatalogRefreshError, match="could not be durably persisted"):
        _refresh(service)

    assert service.active_snapshot_id == first.snapshot_id
    assert get_active_catalog_snapshot_id() == first.snapshot_id


def test_global_database_persistence_failure_does_not_activate_new_catalog(monkeypatch):
    from framework.llm import model_catalog_store

    _patch_sources(monkeypatch, ref="global-db-ref0001")
    monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "postgresql+asyncpg://catalog/catalog")

    async def fail_commit(payload, *, expected_revision, provider_rate_cards):
        assert provider_rate_cards
        return None

    monkeypatch.setattr(model_catalog_store, "commit_model_catalog_snapshot", fail_commit)
    monkeypatch.setattr(model_catalog_store, "model_catalog_refresh_lease", _acquired_catalog_refresh_lease)
    service = ModelCatalogService()

    with pytest.raises(ModelCatalogRefreshError, match="global catalog database"):
        _refresh(service)

    assert service.active_snapshot_id is None
    assert get_active_catalog_snapshot_id() is None


def test_catalog_snapshot_builds_exact_provider_global_rate_cards_for_direct_providers():
    model_ids = (
        "openai/gpt-5.6-sol",
        "openai/gpt-5.5-pro",
        "anthropic/claude-sonnet-4-20250514",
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


def test_generated_cards_are_satisfiable_by_canonical_runtime_dimensions(monkeypatch):
    from framework.billing.attempt_price_snapshot import snapshot_provider_rate_card
    from framework.billing.provider_rate_cards import price_provider_rate_card
    from framework.llm.litellm_service import ProviderChargePlan, _captured_rate_card_dimensions

    _patch_sources(monkeypatch, ref="runtime-dimension-contract")
    service = ModelCatalogService()
    snapshot = _refresh(service)
    cards = model_catalog._provider_rate_cards_for_snapshot(
        snapshot,
        overrides=service._overrides_for_snapshot(snapshot),
    )
    effective_at = datetime.fromisoformat(snapshot.fetched_at)

    assert service.has_catalog_rate_card_pricing(_BEDROCK_MODEL) is True
    assert service.has_catalog_rate_card_pricing("bedrock/not-priced") is False

    openai_card = next(card for card in cards if card.provider == "openai")
    openai_pre_dispatch_snapshot = snapshot_provider_rate_card(
        rate_card=openai_card,
        model_name="openai/gpt-5.5",
        operation="chat_completion",
        request_dimensions={"service_tier": "default"},
        ceiling_usd=Decimal("10"),
        conservative=True,
    )
    assert {rate.dimensions["long_context_tier"] for rate in openai_pre_dispatch_snapshot.rates} >= {
        "standard",
        "above_272000_tokens",
    }
    openai_plan = ProviderChargePlan(
        installation_id="installation-test",
        billing_scope_id="billing-openai",
        credential_version_id="credential-openai",
        provider="openai",
        operation="chat_completion",
        effective_at=effective_at,
        request_dimensions={},
        rate_card=openai_card,
    )
    long_context_dimensions = _captured_rate_card_dimensions(
        charge_plan=openai_plan,
        model="openai/gpt-5.5",
        service_tier="standard",
        billable_input_tokens=272_001,
        cache_write_tokens=0,
        cache_write_ttl=None,
    )

    assert long_context_dimensions == {
        "long_context_tier": "above_272000_tokens",
        "service_tier": "default",
    }
    long_context_charge = price_provider_rate_card(
        rate_card=openai_card,
        model="openai/gpt-5.5",
        operation="chat_completion",
        request_dimensions=long_context_dimensions,
        meter_quantities={"input_tokens": Decimal("1000")},
    )
    assert long_context_charge.total == get_code_model_spec("openai/gpt-5.5").long_context_cost_per_1k_tokens["input"]
    assert all(openai_pre_dispatch_snapshot.contains_charge_line(line) for line in long_context_charge.lines)

    anthropic_card = next(card for card in cards if card.provider == "anthropic")
    pre_dispatch_snapshot = snapshot_provider_rate_card(
        rate_card=anthropic_card,
        model_name="anthropic/claude-sonnet-4-20250514",
        operation="chat_completion",
        request_dimensions={"service_tier": "default"},
        ceiling_usd=Decimal("10"),
        conservative=True,
    )
    assert {rate.dimensions.get("cache_ttl") for rate in pre_dispatch_snapshot.rates} >= {"5m", "1h"}
    anthropic_plan = ProviderChargePlan(
        installation_id="installation-test",
        billing_scope_id="billing-anthropic",
        credential_version_id="credential-anthropic",
        provider="anthropic",
        operation="chat_completion",
        effective_at=effective_at,
        request_dimensions={},
        rate_card=anthropic_card,
    )
    one_hour_dimensions = _captured_rate_card_dimensions(
        charge_plan=anthropic_plan,
        model="anthropic/claude-sonnet-4-20250514",
        service_tier=None,
        billable_input_tokens=100,
        cache_write_tokens=100,
        cache_write_ttl="1h",
    )

    assert one_hour_dimensions == {
        "cache_ttl": "1h",
        "long_context_tier": "standard",
        "service_tier": "default",
    }
    one_hour_charge = price_provider_rate_card(
        rate_card=anthropic_card,
        model="anthropic/claude-sonnet-4-20250514",
        operation="chat_completion",
        request_dimensions=one_hour_dimensions,
        meter_quantities={"cache_write_input_tokens": Decimal("100")},
    )
    expected_one_hour_rate = get_code_model_spec("anthropic/claude-sonnet-4-20250514").cost_per_1k_tokens["input"] * 2
    assert one_hour_charge.lines[0].unit_price == expected_one_hour_rate
    assert one_hour_charge.lines[0].dimensions["cache_ttl"] == "1h"
    assert all(pre_dispatch_snapshot.contains_charge_line(line) for line in one_hour_charge.lines)

    no_cache_dimensions = _captured_rate_card_dimensions(
        charge_plan=anthropic_plan,
        model="anthropic/claude-sonnet-4-20250514",
        service_tier=None,
        billable_input_tokens=100,
        cache_write_tokens=0,
        cache_write_ttl="1h",
    )
    assert "cache_ttl" not in no_cache_dimensions


@pytest.mark.asyncio
async def test_control_database_refresh_commits_rate_cards_with_catalog_head(monkeypatch):
    from framework.llm import model_catalog_store

    _patch_sources(monkeypatch, ref="rate-card-before-head", xai=_XAI_MODELS)
    monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "postgresql+asyncpg://catalog/catalog")
    committed_cards = ()

    async def commit(payload, *, expected_revision, provider_rate_cards):
        nonlocal committed_cards
        assert expected_revision == 0
        committed_cards = provider_rate_cards
        state = model_catalog_store.CatalogStoreState(dict(payload), 1, datetime.now(timezone.utc))
        return model_catalog_store.CatalogCommitResult(True, state)

    monkeypatch.setattr(model_catalog_store, "commit_model_catalog_snapshot", commit)
    monkeypatch.setattr(model_catalog_store, "model_catalog_refresh_lease", _acquired_catalog_refresh_lease)

    snapshot = await ModelCatalogService().refresh()

    assert snapshot.snapshot_id
    persisted_providers = [card.provider for card in committed_cards]
    assert set(persisted_providers) >= {"openai", "anthropic", "bedrock", "openrouter", "xai"}
    assert len(persisted_providers) == len(set(persisted_providers))


@pytest.mark.asyncio
async def test_atomic_rate_card_publication_failure_prevents_catalog_activation(monkeypatch):
    from framework.llm import model_catalog_store

    _patch_sources(monkeypatch, ref="rate-card-persistence-failure")
    monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "postgresql+asyncpg://catalog/catalog")

    async def commit(_payload, *, expected_revision, provider_rate_cards):
        assert expected_revision == 0
        assert provider_rate_cards
        return None

    monkeypatch.setattr(model_catalog_store, "commit_model_catalog_snapshot", commit)
    monkeypatch.setattr(model_catalog_store, "model_catalog_refresh_lease", _acquired_catalog_refresh_lease)
    service = ModelCatalogService()

    with pytest.raises(ModelCatalogRefreshError, match="global catalog database"):
        await service.refresh()

    assert service.active_snapshot_id is None
    assert get_active_catalog_snapshot_id() is None


@pytest.mark.asyncio
async def test_shared_database_mode_mirrors_local_lkg_and_converges_replicas(monkeypatch):
    from framework.llm import model_catalog_store

    _patch_sources(monkeypatch, ref="shared-db-first-ref")
    monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "postgresql+asyncpg://catalog/catalog")
    persisted: dict[str, object] = {}
    history: list[dict[str, object]] = []
    revision = 0
    full_loads = 0

    async def commit(payload, *, expected_revision, provider_rate_cards):
        nonlocal revision
        assert expected_revision == revision
        assert provider_rate_cards
        persisted.clear()
        persisted.update(payload)
        history.append(dict(payload))
        revision += 1
        state = model_catalog_store.CatalogStoreState(dict(payload), revision, datetime.now(timezone.utc))
        return model_catalog_store.CatalogCommitResult(True, state)

    async def load():
        nonlocal full_loads
        full_loads += 1
        if not persisted:
            return None
        return model_catalog_store.CatalogStoreState(dict(persisted), revision, datetime.now(timezone.utc))

    async def load_head():
        if not persisted:
            return None
        snapshot = persisted["snapshot"]
        assert isinstance(snapshot, dict)
        return model_catalog_store.CatalogStoreHead(
            str(snapshot["snapshot_id"]),
            revision,
            datetime.now(timezone.utc),
        )

    async def rollback(*, expected_revision):
        nonlocal revision
        assert expected_revision == revision
        target = history[-2]
        persisted.clear()
        persisted.update(target)
        revision += 1
        state = model_catalog_store.CatalogStoreState(dict(target), revision, datetime.now(timezone.utc))
        return model_catalog_store.CatalogCommitResult(True, state)

    monkeypatch.setattr(model_catalog_store, "commit_model_catalog_snapshot", commit)
    monkeypatch.setattr(model_catalog_store, "load_model_catalog_state", load)
    monkeypatch.setattr(model_catalog_store, "load_model_catalog_head", load_head)
    monkeypatch.setattr(model_catalog_store, "rollback_model_catalog_head", rollback)
    monkeypatch.setattr(model_catalog_store, "model_catalog_refresh_lease", _acquired_catalog_refresh_lease)

    writer = ModelCatalogService()
    first = await writer.refresh()
    assert Path(config_settings.MODEL_CATALOG_SNAPSHOT_PATH).exists()
    assert writer.status()["persisted_snapshot_path"] == "database:model_catalog_snapshots"

    replica = ModelCatalogService()
    assert await replica.load_persisted_snapshot_from_database() is True
    assert replica.active_snapshot_id == first.snapshot_id
    assert get_active_catalog_snapshot_id() == first.snapshot_id
    loads_after_initial_install = full_loads
    assert await replica.load_persisted_snapshot_from_database() is True
    assert full_loads == loads_after_initial_install

    _patch_sources(monkeypatch, ref="shared-db-second-ref")
    second = await writer.refresh()
    assert second.snapshot_id != first.snapshot_id
    assert await replica.load_persisted_snapshot_from_database() is True
    assert replica.active_snapshot_id == second.snapshot_id
    assert get_active_catalog_snapshot_id() == second.snapshot_id

    assert await writer.rollback_with_persistence() is True
    assert writer.active_snapshot_id == first.snapshot_id
    assert await replica.load_persisted_snapshot_from_database() is True
    assert replica.active_snapshot_id == first.snapshot_id
    assert get_active_catalog_snapshot_id() == first.snapshot_id


@pytest.mark.asyncio
async def test_database_load_failure_uses_only_validated_local_lkg(monkeypatch):
    from framework.llm import model_catalog_store

    _patch_sources(monkeypatch, ref="local-lkg-before-db-failure")
    local_snapshot = await ModelCatalogService().refresh()
    clear_spec_overrides()
    monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "postgresql+asyncpg://catalog/catalog")

    async def fail_load():
        raise model_catalog_store.ModelCatalogStoreError("catalog relation does not exist")

    monkeypatch.setattr(model_catalog_store, "load_model_catalog_state", fail_load)
    restored = ModelCatalogService()

    assert await restored.load_persisted_snapshot_from_database() is True
    assert restored.active_snapshot_id == local_snapshot.snapshot_id
    status = restored.status()
    assert status["catalog_ready"] is True
    assert status["snapshot_stale"] is True
    assert "catalog relation does not exist" in status["persisted_snapshot_last_error"]
    assert get_agentflow_model_catalog_ids()


@pytest.mark.asyncio
async def test_database_load_failure_without_validated_local_lkg_surfaces_failure(monkeypatch):
    from framework.llm import model_catalog_store

    monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "postgresql+asyncpg://catalog/catalog")

    async def fail_load():
        raise model_catalog_store.ModelCatalogStoreError("catalog database unreachable")

    monkeypatch.setattr(model_catalog_store, "load_model_catalog_state", fail_load)

    with pytest.raises(ModelCatalogRefreshError, match="catalog database unreachable"):
        await ModelCatalogService().load_persisted_snapshot_from_database()


@pytest.mark.asyncio
async def test_database_sync_failure_keeps_active_validated_catalog_ready(monkeypatch):
    from framework.llm import model_catalog_store

    _patch_sources(monkeypatch, ref="active-before-db-sync-failure")
    service = ModelCatalogService()
    active = await service.refresh()
    Path(config_settings.MODEL_CATALOG_SNAPSHOT_PATH).write_text("{invalid", encoding="utf-8")
    monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "postgresql+asyncpg://catalog/catalog")

    async def fail_load():
        raise model_catalog_store.ModelCatalogStoreError("catalog database unavailable during sync")

    monkeypatch.setattr(model_catalog_store, "load_model_catalog_state", fail_load)

    assert await service.load_persisted_snapshot_from_database() is True
    assert service.active_snapshot_id == active.snapshot_id
    assert service.status()["catalog_ready"] is True
    assert service.status()["snapshot_stale"] is True
    assert get_agentflow_model_catalog_ids()


@pytest.mark.asyncio
async def test_rollback_cas_loser_converges_to_winner_and_returns_false(monkeypatch):
    from framework.llm import model_catalog_store

    _patch_sources(monkeypatch, ref="rollback-cas-first")
    source = ModelCatalogService()
    first = await source.refresh()
    _patch_sources(monkeypatch, ref="rollback-cas-winner")
    winner = await source.refresh()
    clear_spec_overrides()

    monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "postgresql+asyncpg://catalog/catalog")
    service = ModelCatalogService()
    assert service._install_persisted_snapshot(first, source="database:model_catalog_snapshots", ready=True)
    service._database_revision = 4

    async def lose_rollback(*, expected_revision):
        assert expected_revision == 4
        state = model_catalog_store.CatalogStoreState(
            model_catalog._catalog_snapshot_to_payload(winner),
            5,
            datetime.now(timezone.utc),
        )
        return model_catalog_store.CatalogCommitResult(False, state)

    monkeypatch.setattr(model_catalog_store, "rollback_model_catalog_head", lose_rollback)

    assert await service.rollback_with_persistence() is False
    assert service.active_snapshot_id == winner.snapshot_id
    assert service.status()["database_revision"] == 5


@pytest.mark.asyncio
async def test_cold_replica_loads_schema_eight_database_head_and_serves_public_catalog(monkeypatch):
    """Fails when a replica without an LKG cannot install the additive schema-8 head."""
    from framework.llm import model_catalog_store

    _patch_sources(monkeypatch, ref="global-db-ref0002")
    source_service = ModelCatalogService()
    snapshot = await source_service.refresh()
    payload = _schema_eight_payload(snapshot)
    Path(config_settings.MODEL_CATALOG_SNAPSHOT_PATH).unlink()
    clear_spec_overrides()
    monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "postgresql+asyncpg://catalog/catalog")

    async def load_snapshot():
        return model_catalog_store.CatalogStoreState(payload, 1, datetime.now(timezone.utc))

    monkeypatch.setattr(model_catalog_store, "load_model_catalog_state", load_snapshot)
    restored = ModelCatalogService()

    assert await restored.load_persisted_snapshot_from_database() is True
    assert restored.active_snapshot_id == payload["snapshot"]["snapshot_id"]
    assert restored.status()["persisted_snapshot_path"] == "database:model_catalog_snapshots"
    assert "openai/gpt-5.5" in get_agentflow_model_catalog_ids()
    restored_spec = get_model_spec("openrouter/positive/model")
    assert restored_spec is not None
    assert restored_spec.top_p_min == 0.99
    assert restored_spec.top_p_max_inclusive is False
    assert restored_spec.reasoning.provider_default_effort == "none"


@pytest.mark.asyncio
async def test_database_snapshot_restore_does_not_rewrite_atomically_committed_rate_cards(monkeypatch):
    from framework.llm import model_catalog_store

    _patch_sources(monkeypatch, ref="pre-rate-card-migration-head", xai=_XAI_MODELS)
    snapshot = await ModelCatalogService().refresh()
    payload = model_catalog._catalog_snapshot_to_payload(snapshot)
    clear_spec_overrides()
    monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "postgresql+asyncpg://catalog/catalog")
    committed_at = datetime.now(timezone.utc)

    async def load_snapshot():
        return model_catalog_store.CatalogStoreState(payload, 4, committed_at)

    async def load_head():
        return model_catalog_store.CatalogStoreHead(snapshot.snapshot_id, 4, committed_at)

    async def unexpected_external_fetch(_client):
        raise AssertionError("database snapshot restore must not fetch external catalog sources")

    async def unexpected_rate_card_write(*_args, **_kwargs):
        raise AssertionError("database snapshot restore must not rewrite atomically committed rate cards")

    monkeypatch.setattr(model_catalog_store, "load_model_catalog_state", load_snapshot)
    monkeypatch.setattr(model_catalog_store, "load_model_catalog_head", load_head)
    monkeypatch.setattr(model_catalog_store, "commit_model_catalog_snapshot", unexpected_rate_card_write)
    monkeypatch.setattr(model_catalog, "_fetch_litellm_map", unexpected_external_fetch)
    restored = ModelCatalogService()

    assert await restored.load_persisted_snapshot_from_database() is True
    assert restored.active_snapshot_id == snapshot.snapshot_id
    assert restored.status()["database_revision"] == 4

    assert await restored.load_persisted_snapshot_from_database() is True


def test_local_snapshot_restore_without_control_database_never_writes_rate_cards(monkeypatch):
    _patch_sources(monkeypatch, ref="local-restore-no-rate-card-store")
    snapshot = _refresh(ModelCatalogService())
    clear_spec_overrides()
    from framework.billing import provider_rate_cards

    async def unexpected_rate_card_write(_card):
        raise AssertionError("local snapshot restore must not call the control-database rate-card store")

    monkeypatch.setattr(provider_rate_cards, "insert_provider_rate_card", unexpected_rate_card_write)
    restored = ModelCatalogService()

    assert restored.load_persisted_snapshot() is True
    assert restored.active_snapshot_id == snapshot.snapshot_id


@pytest.mark.asyncio
async def test_configured_global_database_miss_uses_validated_local_lkg(monkeypatch):
    from framework.llm import model_catalog_store

    _patch_sources(monkeypatch, ref="global-db-ref0003")
    source_service = ModelCatalogService()
    local_snapshot = await source_service.refresh()

    monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "postgresql+asyncpg://catalog/catalog")

    async def missing_snapshot():
        return None

    monkeypatch.setattr(model_catalog_store, "load_model_catalog_state", missing_snapshot)
    restored = ModelCatalogService()

    assert await restored.load_persisted_snapshot_from_database() is True
    assert restored.active_snapshot_id == local_snapshot.snapshot_id
    status = restored.status()
    assert status["database_revision"] == 0
    assert status["snapshot_stale"] is True
    assert "no committed head" in status["catalog_degraded_reason"]
    assert "no committed head" in status["persisted_snapshot_last_error"]


@pytest.mark.asyncio
async def test_configured_global_database_miss_without_local_lkg_surfaces_failure(monkeypatch):
    from framework.llm import model_catalog_store

    monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "postgresql+asyncpg://catalog/catalog")

    async def missing_snapshot():
        return None

    monkeypatch.setattr(model_catalog_store, "load_model_catalog_state", missing_snapshot)

    with pytest.raises(ModelCatalogRefreshError, match="no committed head"):
        await ModelCatalogService().load_persisted_snapshot_from_database()


@pytest.mark.asyncio
async def test_registry_incompatible_database_head_uses_local_lkg_and_preserves_revision(monkeypatch):
    from framework.llm import model_catalog_store

    _patch_sources(monkeypatch, ref="local-before-rolling-registry-change")
    local_snapshot = await ModelCatalogService().refresh()
    database_payload = model_catalog._catalog_snapshot_to_payload(local_snapshot)
    duplicate_id = "openai/gpt-5.5"
    duplicate_spec = model_catalog.replace(
        get_code_model_spec(duplicate_id),
        catalog_source="litellm",
        catalog_discovered_at="2026-08-21T00:00:00+00:00",
    )
    database_payload["snapshot"]["discovered"][duplicate_id] = model_catalog._dataclass_payload(duplicate_spec)
    database_payload["snapshot"]["provenance"][duplicate_id] = "litellm"
    clear_spec_overrides()
    monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "postgresql+asyncpg://catalog/catalog")

    async def incompatible_head():
        return model_catalog_store.CatalogStoreState(database_payload, 23, datetime.now(timezone.utc))

    monkeypatch.setattr(model_catalog_store, "load_model_catalog_state", incompatible_head)
    restored = ModelCatalogService()

    assert await restored.load_persisted_snapshot_from_database() is True
    assert restored.active_snapshot_id == local_snapshot.snapshot_id
    status = restored.status()
    assert status["database_revision"] == 23
    assert status["snapshot_stale"] is True
    assert "duplicate code-owned canonical model" in status["catalog_degraded_reason"]
    assert "duplicate code-owned canonical model" in status["persisted_snapshot_last_error"]


@pytest.mark.asyncio
async def test_warm_replica_keeps_local_lkg_for_unsupported_future_schema(monkeypatch):
    """Fails when an unreadable database head replaces or withdraws a validated local LKG."""
    from framework.llm import model_catalog_store

    _patch_sources(monkeypatch, ref="local-before-future-schema")
    local_snapshot = await ModelCatalogService().refresh()
    database_payload = model_catalog._catalog_snapshot_to_payload(local_snapshot)
    database_payload["schema_version"] = 9
    clear_spec_overrides()
    monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "postgresql+asyncpg://catalog/catalog")

    async def unsupported_head():
        return model_catalog_store.CatalogStoreState(database_payload, 24, datetime.now(timezone.utc))

    monkeypatch.setattr(model_catalog_store, "load_model_catalog_state", unsupported_head)
    restored = ModelCatalogService()

    assert await restored.load_persisted_snapshot_from_database() is True
    assert restored.active_snapshot_id == local_snapshot.snapshot_id
    status = restored.status()
    assert status["catalog_ready"] is True
    assert status["database_revision"] == 24
    assert status["snapshot_stale"] is True
    assert "schema version is unsupported" in status["catalog_degraded_reason"]
    assert "schema version is unsupported" in status["persisted_snapshot_last_error"]


@pytest.mark.asyncio
async def test_invalid_legacy_database_head_can_be_replaced_at_its_monotonic_revision(monkeypatch):
    from framework.llm import model_catalog_store

    _patch_sources(monkeypatch, ref="legacy-db-recovery")
    source = ModelCatalogService()
    valid = await source.refresh()
    legacy_payload = model_catalog._catalog_snapshot_to_payload(valid)
    legacy_payload["snapshot"]["snapshot_id"] = "catalog:legacy-id-format"
    monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "postgresql+asyncpg://catalog/catalog")

    async def load_legacy():
        return model_catalog_store.CatalogStoreState(legacy_payload, 7, datetime.now(timezone.utc))

    observed_revision: list[int] = []

    async def commit_replacement(payload, *, expected_revision, provider_rate_cards):
        observed_revision.append(expected_revision)
        assert provider_rate_cards
        state = model_catalog_store.CatalogStoreState(dict(payload), 8, datetime.now(timezone.utc))
        return model_catalog_store.CatalogCommitResult(True, state)

    monkeypatch.setattr(model_catalog_store, "load_model_catalog_state", load_legacy)
    monkeypatch.setattr(model_catalog_store, "commit_model_catalog_snapshot", commit_replacement)
    monkeypatch.setattr(model_catalog_store, "model_catalog_refresh_lease", _acquired_catalog_refresh_lease)
    restored = ModelCatalogService()

    assert await restored.load_persisted_snapshot_from_database() is True
    assert restored.status()["snapshot_stale"] is True
    replacement = await restored.refresh()

    assert observed_revision == [7]
    assert restored.active_snapshot_id == replacement.snapshot_id
    assert restored.status()["database_revision"] == 8


# ---------------------------------------------------------------------------
# Per-model validation
# ---------------------------------------------------------------------------


def test_litellm_rate_spike_does_not_replace_reviewed_direct_provider_rate_card(monkeypatch):
    _patch_sources(monkeypatch)
    service = ModelCatalogService()
    _refresh(service)
    raw_map = {key: dict(entry) for key, entry in _LITELLM_MAP.items()}
    raw_map["gpt-5.5"]["input_cost_per_token"] = raw_map["gpt-5.5"]["input_cost_per_token"] * 10
    _patch_sources(monkeypatch, raw_map=raw_map)
    snapshot = _refresh(service)

    assert (
        snapshot.facts["openai/gpt-5.5"].cost_per_1k_tokens == get_code_model_spec("openai/gpt-5.5").cost_per_1k_tokens
    )


def test_negative_xai_litellm_rate_does_not_replace_reviewed_code_rate(monkeypatch):
    raw_map = {key: dict(entry) for key, entry in _LITELLM_MAP.items()}
    raw_map["xai/grok-3"]["output_cost_per_token"] = -1.5e-05
    _patch_sources(monkeypatch, raw_map=raw_map)
    snapshot = _refresh(ModelCatalogService())

    assert snapshot.facts["xai/grok-3"].cost_per_1k_tokens == get_code_model_spec("xai/grok-3").cost_per_1k_tokens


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


@pytest.mark.parametrize(
    ("pricing", "expected_input", "expected_kind"),
    [
        ({"prompt": "0", "completion": "0"}, 0.0, "zero_rate"),
        ({"prompt": "0.000002", "completion": "0.0000125"}, 0.002, "rate_change_exceeds_bounds"),
    ],
)
def test_authoritative_openrouter_price_anomalies_apply_and_remain_diagnostic(
    monkeypatch,
    pricing,
    expected_input,
    expected_kind,
):
    openrouter = json.loads(json.dumps(_OPENROUTER_MODELS))
    openrouter["openai/gpt-5.4-nano"]["pricing"] = pricing
    _patch_sources(monkeypatch, openrouter=openrouter)

    snapshot = _refresh(ModelCatalogService())

    model_id = "openrouter/openai/gpt-5.4-nano"
    assert snapshot.facts[model_id].cost_per_1k_tokens["input"] == Decimal(str(expected_input))
    assert get_model_spec(model_id).cost_per_1k_tokens["input"] == Decimal(str(expected_input))
    assert any(finding["model"] == model_id and finding["kind"] == expected_kind for finding in snapshot.warnings)


def test_authoritative_xai_price_spike_applies_and_remains_diagnostic(monkeypatch):
    xai_models = json.loads(json.dumps(_XAI_MODELS))
    xai_models[0]["prompt_text_token_price"] *= 10
    xai_models[0]["completion_text_token_price"] *= 10
    _patch_sources(monkeypatch, xai=xai_models)

    snapshot = _refresh(ModelCatalogService())

    model_id = "xai/grok-3"
    assert snapshot.facts[model_id].cost_per_1k_tokens["input"] == Decimal("0.03")
    assert get_model_spec(model_id).cost_per_1k_tokens["input"] == Decimal("0.03")
    assert any(
        finding["model"] == model_id and finding["kind"] == "rate_change_exceeds_bounds"
        for finding in snapshot.warnings
    )


def test_litellm_tier_spike_does_not_replace_reviewed_direct_provider_tier(monkeypatch):
    raw_map = {key: dict(entry) for key, entry in _LITELLM_MAP.items()}
    raw_map["gemini/gemini-2.5-pro"]["input_cost_per_token_above_200k_tokens"] = (
        raw_map["gemini/gemini-2.5-pro"]["input_cost_per_token_above_200k_tokens"] * 10
    )
    _patch_sources(monkeypatch, raw_map=raw_map)
    snapshot = _refresh(ModelCatalogService())

    assert (
        snapshot.facts["gemini/gemini-2.5-pro"].long_context_cost_per_1k_tokens
        == get_code_model_spec("gemini/gemini-2.5-pro").long_context_cost_per_1k_tokens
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
    # Google is a direct provider, so LiteLLM never supplies its service-tier
    # tables either -- there is no upstream cache-write price to ignore.
    assert facts.service_tier_cost_per_1k_tokens is None
    assert facts.long_context_service_tier_cost_per_1k_tokens is None


def test_zero_rate_from_an_authoritative_source_is_reported_and_applied(monkeypatch):
    """A route's own publisher dropping a rate to zero is news, not a bad read.

    OpenRouter and xAI publish the prices of the routes they sell, so a zero
    that trips the bounds check is recorded as a non-blocking finding and the
    provider's number is applied. Refusing it would keep billing a stale rate
    the provider no longer charges.
    """
    canonical_id = "openrouter/anthropic/claude-sonnet-4.6"
    entry = {
        "id": "anthropic/claude-sonnet-4.6",
        "pricing": {
            "prompt": "0",
            "completion": "0.0000175",
            "input_cache_read": "0.00000035",
            "input_cache_write": "0.00000375",
        },
        "context_length": 1_000_000,
        "top_provider": {"max_completion_tokens": 64_000},
    }
    _patch_sources(monkeypatch, openrouter={"anthropic/claude-sonnet-4.6": entry})

    snapshot = _refresh(ModelCatalogService())

    assert [finding for finding in snapshot.rejected if finding["model"] == canonical_id] == []
    anomaly = next(
        finding for finding in snapshot.warnings if finding["model"] == canonical_id and finding["kind"] == "zero_rate"
    )
    assert anomaly["field"] == "cost_per_1k_tokens.input"
    assert get_model_spec(canonical_id).cost_per_1k_tokens["input"] == Decimal(0)


def test_missing_dynamic_rate_may_correct_an_active_overlay():
    code_spec = get_code_model_spec("xai/grok-3")
    effective_spec = replace(
        code_spec,
        cost_per_1k_tokens={**code_spec.cost_per_1k_tokens, "cache_write": 0.003},
    )
    facts = model_catalog._merge_xai_facts(code_spec, None, _XAI_MODELS[0])
    assert facts is not None

    assert model_catalog._validate_model_facts("xai/grok-3", effective_spec, facts) is None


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
    assert get_model_spec("openai/gpt-5.5").cost_per_1k_tokens["input"] == Decimal("0.005")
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
    assert discovered_id in snapshot.available_model_ids
    assert discovered_id in get_catalog_model_ids()
    assert discovered_id in get_known_model_ids()
    assert discovered_id in get_agentflow_model_catalog_ids()
    assert discovered_id not in get_supported_model_ids()
    assert is_supported_model(discovered_id) is False
    assert normalize_supported_model_id(discovered_id) == discovered_id
    spec = get_model_spec(discovered_id)
    assert spec is not None
    assert snapshot.provenance[discovered_id] == "openrouter"
    assert spec.provider == "openrouter"
    assert spec.supports_vision is True
    assert spec.supports_tools is True
    assert spec.supports_top_p is False
    assert spec.supports_json_schema_response_format is True
    assert spec.supported_text_verbosity == ("low", "medium", "high")
    assert spec.context_window == 12345
    assert spec.max_tokens == 6789
    assert spec.cost_per_1k_tokens == {
        "input": Decimal("0.0001"),
        "output": Decimal("0.0002"),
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
    assert code_rates["cache_write"] == Decimal("0.00375")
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
    assert applied_rates["input"] == Decimal("0.0035")
    assert applied_rates["cache_write"] == code_rates["cache_write"]
    assert snapshot.facts[canonical_id].cost_per_1k_tokens["cache_write"] == code_rates["cache_write"]
    assert [finding for finding in snapshot.rejected if finding["model"] == canonical_id] == []
    assert [finding for finding in snapshot.warnings if finding["model"] == canonical_id] == [
        {
            "model": canonical_id,
            "field": "cost_per_1k_tokens.cache_write",
            "kind": "retained_published_rate",
            "code_value": "0.00375",
            "applied_value": "0.00375",
        }
    ]
    # The route bills its published rate, not a conservative estimate.
    breakdown = compute_cost(model_name=canonical_id, input_tokens=0, output_tokens=0, cache_write_tokens=1_000)
    assert breakdown["cache_write_cost_usd"] == Decimal("0.00375")
    assert breakdown["execution_charge"].source == "rate_card"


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
    assert get_model_spec(canonical_id).cost_per_1k_tokens["cache_write"] == Decimal("0.0015")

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


def test_openrouter_source_removes_stale_litellm_only_routes(monkeypatch):
    raw_map = dict(_LITELLM_MAP)
    raw_map["openrouter/stale/model"] = {
        "litellm_provider": "openrouter",
        "mode": "chat",
        "input_cost_per_token": 0.000001,
        "output_cost_per_token": 0.000002,
        "max_input_tokens": 32768,
        "supports_function_calling": True,
    }
    _patch_sources(monkeypatch, raw_map=raw_map, openrouter=_OPENROUTER_MODELS)

    snapshot = _refresh(ModelCatalogService())

    stale_id = "openrouter/stale/model"
    assert stale_id not in snapshot.discovered
    assert stale_id not in snapshot.available_model_ids
    assert stale_id not in get_catalog_model_ids()


def test_openrouter_source_keeps_model_when_litellm_has_no_entry(monkeypatch):
    _patch_sources(monkeypatch, openrouter=_OPENROUTER_LAGUNA_MODELS)

    snapshot = _refresh(ModelCatalogService())

    expected_ids = {f"openrouter/{model_id}" for model_id in _OPENROUTER_LAGUNA_MODELS}
    assert expected_ids <= snapshot.available_model_ids
    assert expected_ids <= set(get_agentflow_model_catalog_ids())
    assert expected_ids <= (set(snapshot.facts) | set(snapshot.discovered))
    assert "openrouter/poolside/laguna-s-2.1" in snapshot.facts
    assert expected_ids - {"openrouter/poolside/laguna-s-2.1"} <= set(snapshot.discovered)
    assert all(snapshot.provenance[model_id] == "openrouter" for model_id in expected_ids)

    paid_spec = get_model_spec("openrouter/poolside/laguna-s-2.1")
    free_spec = get_model_spec("openrouter/poolside/laguna-xs-2.1:free")
    assert paid_spec is not None
    assert free_spec is not None
    assert paid_spec.context_window == 1048576
    assert paid_spec.cost_per_1k_tokens["input"] == Decimal("0.00009")
    assert paid_spec.cost_per_1k_tokens["output"] == Decimal("0.00018")
    assert free_spec.context_window == 262144
    assert free_spec.cost_per_1k_tokens == {
        "input": Decimal("0"),
        "output": Decimal("0"),
        "cached": None,
        "cache_write": None,
    }


def test_openrouter_source_keeps_model_when_provider_has_no_token_rates(monkeypatch):
    openrouter = {
        "provider/model-without-token-table": {
            "id": "provider/model-without-token-table",
            "name": "Model Without Token Table",
            "context_length": 131072,
            "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]},
            "supported_parameters": ["tools"],
            "top_provider": {"max_completion_tokens": 16384},
        }
    }
    _patch_sources(monkeypatch, openrouter=openrouter)

    snapshot = _refresh(ModelCatalogService())

    model_id = "openrouter/provider/model-without-token-table"
    assert model_id in snapshot.available_model_ids
    assert model_id in snapshot.discovered
    assert model_id in get_agentflow_model_catalog_ids()
    spec = get_model_spec(model_id)
    assert spec is not None
    assert spec.cost_per_1k_tokens is None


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


def test_openrouter_non_text_models_remain_visible_but_are_not_invocable(monkeypatch):
    model_id = "image-only/model"
    _patch_sources(
        monkeypatch,
        openrouter={
            "text/model": {
                "id": "text/model",
                "pricing": {"prompt": "0.1", "completion": "0.2"},
                "architecture": {
                    "input_modalities": ["text"],
                    "output_modalities": ["text"],
                },
            },
            model_id: {
                "id": model_id,
                "name": "Image Only",
                "pricing": {"prompt": "0.1", "completion": "0.2"},
                "architecture": {
                    "input_modalities": ["image"],
                    "output_modalities": ["image"],
                },
            },
        },
    )

    snapshot = _refresh(ModelCatalogService())
    canonical_id = f"openrouter/{model_id}"

    assert canonical_id in snapshot.discovered
    assert canonical_id in get_model_access_catalog_ids()
    assert canonical_id in snapshot.available_model_ids
    assert canonical_id not in get_agentflow_model_catalog_ids()
    assert snapshot.discovered[canonical_id].supports_tools is False


def test_openrouter_keeps_valid_id_when_optional_context_and_tool_metadata_are_absent(monkeypatch):
    model_id = "provider/model-with-unknown-metadata"
    _patch_sources(
        monkeypatch,
        openrouter={
            model_id: {
                "id": model_id,
                "pricing": {"prompt": "0.000001", "completion": "0.000002"},
            }
        },
    )

    snapshot = _refresh(ModelCatalogService())

    canonical_id = f"openrouter/{model_id}"
    assert canonical_id in snapshot.available_model_ids
    assert canonical_id in snapshot.discovered
    assert snapshot.discovered[canonical_id].context_window is None
    assert snapshot.discovered[canonical_id].supports_tools is None
    assert canonical_id in get_model_access_catalog_ids()
    assert canonical_id not in get_agentflow_model_catalog_ids()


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
            ("xhigh", "medium", "low"),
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
    assert snapshot.discovered[live_openrouter_id].cost_per_1k_tokens is not None
    # The direct-provider sibling stays visible too, but unpriced: LiteLLM is
    # never a pricing authority for a direct provider.
    assert snapshot.discovered[discovered_id].cost_per_1k_tokens is None
    assert discovered_id in get_catalog_model_ids()
    assert discovered_id in get_known_model_ids()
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
    assert spec.reasoning.supported_efforts == ("none", "low", "medium", "high")
    assert spec.supported_text_verbosity == ("low", "medium", "high")
    assert spec.cost_per_1k_tokens is None


def test_litellm_discovery_retains_unpriced_model_and_roundtrips_exact_availability(monkeypatch):
    raw_map = dict(_LITELLM_MAP)
    raw_map["gpt-unpriced-preview"] = {
        "litellm_provider": "openai",
        "mode": "chat",
        "max_input_tokens": 131072,
        "max_output_tokens": 8192,
        "supports_function_calling": True,
    }
    raw_map["gpt-incomplete-preview"] = {
        "litellm_provider": "openai",
        "mode": "chat",
        "input_cost_per_token": 0.000001,
        "output_cost_per_token": 0.000002,
        "supports_function_calling": True,
    }
    raw_map["gpt-unknown-tools-preview"] = {
        "litellm_provider": "openai",
        "mode": "chat",
        "max_input_tokens": 65536,
    }
    raw_map["gpt-explicit-no-tools-preview"] = {
        "litellm_provider": "openai",
        "mode": "chat",
        "max_input_tokens": 65536,
        "supports_function_calling": False,
    }
    _patch_sources(monkeypatch, raw_map=raw_map)

    snapshot = _refresh(ModelCatalogService())

    unpriced_id = "openai/gpt-unpriced-preview"
    incomplete_id = "openai/gpt-incomplete-preview"
    unknown_tools_id = "openai/gpt-unknown-tools-preview"
    no_tools_id = "openai/gpt-explicit-no-tools-preview"
    assert snapshot.discovered[unpriced_id].cost_per_1k_tokens is None
    assert unpriced_id in snapshot.available_model_ids
    assert snapshot.discovered[incomplete_id].context_window is None
    assert incomplete_id in snapshot.available_model_ids
    assert snapshot.discovered[unknown_tools_id].supports_tools is None
    assert unknown_tools_id in snapshot.available_model_ids
    assert unknown_tools_id in get_model_access_catalog_ids()
    assert unknown_tools_id not in get_agentflow_model_catalog_ids()
    assert snapshot.discovered[no_tools_id].supports_tools is False
    assert no_tools_id in snapshot.available_model_ids
    assert no_tools_id not in get_agentflow_model_catalog_ids()
    assert snapshot.available_model_ids <= (set(get_supported_model_ids()) | set(snapshot.discovered))
    assert set(snapshot.discovered) <= snapshot.available_model_ids

    restored = model_catalog._catalog_snapshot_from_payload(model_catalog._catalog_snapshot_to_payload(snapshot))
    assert restored.available_model_ids == snapshot.available_model_ids
    assert restored.discovered[unpriced_id].cost_per_1k_tokens is None
    assert restored.discovered[incomplete_id].context_window is None
    assert restored.discovered[unknown_tools_id].supports_tools is None


def test_litellm_aliases_collapse_without_retiring_code_owned_models(monkeypatch):
    raw_map = dict(_LITELLM_MAP)
    raw_map["claude-sonnet-4-5"] = dict(raw_map["claude-sonnet-4-5-20250929"])
    _patch_sources(monkeypatch, raw_map=raw_map)

    snapshot = _refresh(ModelCatalogService())

    alias_id = "anthropic/claude-sonnet-4-5"
    canonical_id = "anthropic/claude-sonnet-4-5-20250929"
    live_catalog_ids = get_agentflow_model_catalog_ids()

    assert get_canonical_model_id(alias_id) == canonical_id
    assert alias_id not in snapshot.discovered
    assert alias_id not in live_catalog_ids
    assert live_catalog_ids.count(canonical_id) == 1
    assert "anthropic/claude-opus-4-7" in live_catalog_ids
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
    _patch_sources(monkeypatch, raw_map=raw_map)

    _refresh(ModelCatalogService())

    spec = get_model_spec("openai/generic-format-model")
    assert spec is not None
    assert spec.supports_json_schema_response_format is False


def test_litellm_tool_capability_preserves_unknown_vs_explicit_unsupported(monkeypatch):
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
    _patch_sources(monkeypatch, raw_map=raw_map)

    _refresh(ModelCatalogService())

    no_tools = get_model_spec("openai/gpt-no-tools")
    unknown_tools = get_model_spec("openai/gpt-unverified-tools")
    assert no_tools is not None
    assert unknown_tools is not None
    assert no_tools.supports_tools is False
    assert unknown_tools.supports_tools is None
    assert "openai/gpt-no-tools" not in get_agentflow_model_catalog_ids()
    assert "openai/gpt-unverified-tools" in get_model_access_catalog_ids()
    assert "openai/gpt-unverified-tools" not in get_agentflow_model_catalog_ids()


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
    _patch_sources(monkeypatch, raw_map=raw_map)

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
    _patch_sources(monkeypatch, raw_map=raw_map)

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


def test_openrouter_source_outage_does_not_publish_new_openrouter_prices(monkeypatch):
    """A carried-forward partition keeps its committed prices; it never invents new ones."""
    _patch_sources(monkeypatch)
    service = ModelCatalogService()
    first = _refresh(service)
    first_openrouter_facts = {
        model_id: facts for model_id, facts in first.facts.items() if model_id.startswith("openrouter/")
    }
    _patch_sources(monkeypatch, openrouter=None)

    second = _refresh(service)

    assert service.active_snapshot_id == second.snapshot_id
    assert {
        model_id: facts for model_id, facts in second.facts.items() if model_id.startswith("openrouter/")
    } == first_openrouter_facts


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
    assert effective.reasoning == code_spec.reasoning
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
    assert set(get_agentflow_model_catalog_ids()) == set(get_supported_model_ids())
    assert service.status()["snapshot_active"] is False


def test_refresh_persists_snapshot_and_startup_load_restores_it(monkeypatch):
    _patch_sources(monkeypatch, openrouter=_OPENROUTER_MODELS)
    path = Path(config_settings.MODEL_CATALOG_SNAPSHOT_PATH)
    service = ModelCatalogService()

    snapshot = _refresh(service)

    assert path.exists()
    assert snapshot.discovered
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["schema_version"] == 7
    assert "available_model_ids" in payload["snapshot"]
    assert payload["snapshot"]["source_versions"]["litellm"] == "abc123def456"
    assert payload["snapshot"]["provenance"]["openrouter/not-curated/model"] == "openrouter"
    assert "thinking_mechanism" not in payload["snapshot"]["discovered"]["openrouter/not-curated/model"]
    assert payload["snapshot"]["discovered"]["openrouter/not-curated/model"]["reasoning"]["state"] == "unknown"
    assert service.status()["persisted_snapshot_path"] == str(path)
    clear_spec_overrides()

    restored = ModelCatalogService()

    assert restored.load_persisted_snapshot() is True
    assert get_active_catalog_snapshot_id() == snapshot.snapshot_id
    assert "openrouter/not-curated/model" in get_catalog_model_ids()
    assert "openrouter/not-curated/model" in get_agentflow_model_catalog_ids()
    assert get_model_spec("openrouter/not-curated/model").context_window == 12345
    assert get_model_spec("openrouter/not-curated/model").supports_tools is True
    status = restored.status()
    assert status["persisted_snapshot_loaded"] is True
    assert status["persisted_snapshot_last_error"] is None
    assert status["catalog_ready"] is True
    assert status["snapshot_stale"] is True
    restored.clear()
    assert restored.status()["persisted_snapshot_loaded"] is False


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


def test_schema_seven_writer_omits_schema_eight_capability_fields(monkeypatch):
    monkeypatch.setattr(config_settings, "MODEL_CATALOG_SNAPSHOT_WRITE_SCHEMA_VERSION", 7)
    _patch_sources(monkeypatch, openrouter=_OPENROUTER_MODELS)
    snapshot = _refresh(ModelCatalogService())
    capabilities = ReasoningCapabilities(
        state="supported",
        effort_support="allowlist",
        supported_efforts=("low", "none"),
        default_effort="low",
        provider_default_effort="none",
        supports_enabled=True,
        supports_disabled=True,
    )
    discovered = dict(snapshot.discovered)
    discovered["openrouter/positive/model"] = replace(
        discovered["openrouter/positive/model"],
        reasoning=capabilities,
        top_p_min=0.99,
        top_p_max=1.0,
        top_p_max_inclusive=False,
    )
    facts = dict(snapshot.facts)
    facts_model_id = next(iter(facts))
    facts[facts_model_id] = replace(facts[facts_model_id], reasoning=capabilities)

    payload = model_catalog._catalog_snapshot_to_payload(replace(snapshot, facts=facts, discovered=discovered))

    assert payload["schema_version"] == 7
    persisted_spec = payload["snapshot"]["discovered"]["openrouter/positive/model"]
    assert "top_p_min" not in persisted_spec
    assert "top_p_max" not in persisted_spec
    assert "top_p_max_inclusive" not in persisted_spec
    assert "provider_default_effort" not in persisted_spec["reasoning"]
    assert "provider_default_effort" not in payload["snapshot"]["facts"][facts_model_id]["reasoning"]


def test_schema_eight_writer_emits_extended_capabilities_only_when_activated(monkeypatch):
    """Fails when the explicit schema-8 activation does not publish the reviewed fields."""
    monkeypatch.setattr(config_settings, "MODEL_CATALOG_SNAPSHOT_WRITE_SCHEMA_VERSION", 8)
    _patch_sources(monkeypatch, openrouter=_OPENROUTER_MODELS)
    snapshot = _refresh(ModelCatalogService())
    capabilities = ReasoningCapabilities(
        state="supported",
        effort_support="allowlist",
        supported_efforts=("low", "none"),
        default_effort="low",
        provider_default_effort="none",
        supports_enabled=True,
        supports_disabled=True,
    )
    discovered = dict(snapshot.discovered)
    discovered["openrouter/positive/model"] = replace(
        discovered["openrouter/positive/model"],
        reasoning=capabilities,
        top_p_min=0.99,
        top_p_max=1.0,
        top_p_max_inclusive=False,
    )

    payload = model_catalog._catalog_snapshot_to_payload(replace(snapshot, discovered=discovered))

    assert payload["schema_version"] == 8
    persisted_spec = payload["snapshot"]["discovered"]["openrouter/positive/model"]
    assert persisted_spec["top_p_min"] == 0.99
    assert persisted_spec["top_p_max"] == 1.0
    assert persisted_spec["top_p_max_inclusive"] is False
    assert persisted_spec["reasoning"]["provider_default_effort"] == "none"
    assert model_catalog._catalog_snapshot_from_payload(payload).snapshot_id == snapshot.snapshot_id


def test_reader_preserves_recognized_schema_eight_capability_fields(monkeypatch):
    _patch_sources(monkeypatch, openrouter=_OPENROUTER_MODELS)
    snapshot = _refresh(ModelCatalogService())

    restored = model_catalog._catalog_snapshot_from_payload(_schema_eight_payload(snapshot))

    spec = restored.discovered["openrouter/positive/model"]
    assert spec.top_p_min == 0.99
    assert spec.top_p_max == 1.0
    assert spec.top_p_max_inclusive is False
    assert spec.reasoning.default_effort == "low"
    assert spec.reasoning.provider_default_effort == "none"


def test_schema_eight_reader_rejects_unknown_model_spec_fields(monkeypatch):
    _patch_sources(monkeypatch, openrouter=_OPENROUTER_MODELS)
    snapshot = _refresh(ModelCatalogService())
    payload = _schema_eight_payload(snapshot)
    payload["snapshot"]["discovered"]["openrouter/positive/model"]["unreviewed_capability"] = True

    with pytest.raises(ModelCatalogSnapshotLoadError, match="is invalid"):
        model_catalog._catalog_snapshot_from_payload(payload)


def test_schema_eight_reader_rejects_invalid_top_p_interval(monkeypatch):
    _patch_sources(monkeypatch, openrouter=_OPENROUTER_MODELS)
    snapshot = _refresh(ModelCatalogService())
    payload = _schema_eight_payload(snapshot)
    payload["snapshot"]["discovered"]["openrouter/positive/model"]["top_p_min"] = 1.0

    with pytest.raises(ModelCatalogSnapshotLoadError, match="invalid rate metadata"):
        model_catalog._catalog_snapshot_from_payload(payload)


def test_snapshot_identity_changes_when_openrouter_payload_changes(monkeypatch):
    _patch_sources(monkeypatch, ref="same-litellm-ref", openrouter=dict(_OPENROUTER_MODELS))
    service = ModelCatalogService()
    first = _refresh(service)

    changed_openrouter = {model_id: dict(entry) for model_id, entry in _OPENROUTER_MODELS.items()}
    changed_openrouter["openai/gpt-5.4-nano"] = {
        **changed_openrouter["openai/gpt-5.4-nano"],
        "pricing": {"prompt": "0.0000003", "completion": "0.0000015"},
    }
    _patch_sources(monkeypatch, ref="same-litellm-ref", openrouter=changed_openrouter)
    second = _refresh(service)

    assert first.source_versions["litellm"] == second.source_versions["litellm"] == "same-litellm-ref"
    assert first.source_versions["openrouter"] != second.source_versions["openrouter"]
    assert first.snapshot_id != second.snapshot_id
    assert get_model_spec("openrouter/openai/gpt-5.4-nano").cost_per_1k_tokens["input"] == Decimal("0.0003")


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


def test_persisted_snapshot_id_must_match_source_versions(monkeypatch):
    _patch_sources(monkeypatch)
    path = Path(config_settings.MODEL_CATALOG_SNAPSHOT_PATH)
    _refresh(ModelCatalogService())
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["snapshot"]["snapshot_id"] = "catalog:tampered"
    path.write_text(json.dumps(payload), encoding="utf-8")
    clear_spec_overrides()
    service = ModelCatalogService()

    assert service.load_persisted_snapshot() is False
    assert "does not match source_versions" in service.status()["persisted_snapshot_last_error"]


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


def test_persisted_discovered_spec_requires_reasoning_capabilities(monkeypatch):
    _patch_sources(monkeypatch, openrouter=_OPENROUTER_MODELS)
    path = Path(config_settings.MODEL_CATALOG_SNAPSHOT_PATH)
    _refresh(ModelCatalogService())
    payload = json.loads(path.read_text(encoding="utf-8"))
    del payload["snapshot"]["discovered"]["openrouter/not-curated/model"]["reasoning"]
    path.write_text(json.dumps(payload), encoding="utf-8")
    clear_spec_overrides()
    service = ModelCatalogService()

    assert service.load_persisted_snapshot() is False
    assert "missing reasoning" in service.status()["persisted_snapshot_last_error"]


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
    original_apply = service._apply

    def fail_apply(snapshot, *, overrides=None):
        if snapshot.snapshot_id != first.snapshot_id:
            raise ValueError("invalid discovered model")
        return original_apply(snapshot, overrides=overrides)

    monkeypatch.setattr(service, "_apply", fail_apply)

    with pytest.raises(ModelCatalogRefreshError, match="registry validation"):
        _refresh(service)

    assert service.active_snapshot_id == first.snapshot_id
    assert get_active_catalog_snapshot_id() == first.snapshot_id
    assert get_agentflow_model_catalog_ids()


def test_rollback_swaps_active_and_previous(monkeypatch):
    _patch_sources(monkeypatch, ref="firstref00001")
    service = ModelCatalogService()
    _refresh(service)
    _patch_sources(monkeypatch, ref="secondref0002")
    _refresh(service)
    second = service._active
    assert second is not None
    assert get_active_catalog_snapshot_id() == second.snapshot_id

    assert asyncio.run(service.rollback_with_persistence()) is True
    first = service._active
    assert first is not None
    assert get_active_catalog_snapshot_id() == first.snapshot_id
    assert get_model_spec("openai/gpt-5.5").context_window == 1050000
    assert "openai/gpt-5.5" in get_agentflow_model_catalog_ids()

    # Rollback is a swap, so a second call returns to the newer snapshot.
    assert asyncio.run(service.rollback_with_persistence()) is True
    assert get_active_catalog_snapshot_id() == second.snapshot_id


def test_rollback_without_previous_snapshot_returns_false():
    assert asyncio.run(ModelCatalogService().rollback_with_persistence()) is False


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


def test_status_reports_drift_with_provenance(monkeypatch):
    _patch_sources(monkeypatch, xai=_XAI_MODELS)
    service = ModelCatalogService()
    _refresh(service)
    status = service.status()
    assert status["snapshot_active"] is True
    assert status["snapshot_id"] == service.active_snapshot_id
    assert status["source_versions"]["litellm"] == "abc123def456"
    assert status["snapshot_stale"] is False
    assert status["snapshot_age_seconds"] is not None
    assert status["refresh_interval_seconds"] == config_settings.MODEL_CATALOG_REFRESH_INTERVAL_SECONDS
    assert status["applied_count"] == 10
    drift_by_key = {(entry["model"], entry["field"]): entry for entry in status["drift"]}
    grok_drift = drift_by_key[("xai/grok-3", "max_tokens")]
    assert grok_drift["code_value"] == 8192
    assert grok_drift["effective_value"] == 131072
    assert grok_drift["provenance"] == "xai"
    assert not any(
        entry["model"].startswith(("openai/", "anthropic/", "bedrock/", "gemini/")) and "cost" in entry["field"]
        for entry in status["drift"]
    )


def test_refresh_projects_provider_rates_into_litellm_with_snapshot_provenance(monkeypatch):
    _patch_sources(monkeypatch, xai=_XAI_MODELS)
    projected_map: dict[str, dict] = {}
    monkeypatch.setattr(litellm, "model_cost", projected_map, raising=False)
    monkeypatch.setattr(config_settings, "MODEL_CATALOG_LITELLM_PROJECTION_ENABLED", True)

    service = ModelCatalogService()
    snapshot = _refresh(service)

    assert projected_map["openai/gpt-5.5"]["agentflow_pricing_version"] == snapshot.snapshot_id
    assert projected_map["openai/gpt-5.5"]["agentflow_cost_source"] == "published_rate"
    assert service.status()["litellm_projection"]["managed_keys"]
    assert service.status()["litellm_projection_error"] is None

    service.clear()
    assert projected_map == {}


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
