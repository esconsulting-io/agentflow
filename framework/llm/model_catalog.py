"""Refreshable model-catalog overlay for the canonical model registry.

External sources feed validated facts — per-1k pricing, long-context tiers,
context windows, max output tokens, and provider-published reasoning
capabilities — that are overlaid onto the
code-owned registry. LiteLLM supplements direct-provider routing metadata but
does not retire code-owned models with valid direct-provider rate cards. The
same refresh retains provider-specific discoveries
for credential-scoped BYO without changing the code-owned platform defaults:

- LiteLLM raw map: route discovery, deprecation dates, and capability/token
  metadata. It never owns direct-provider prices.
- xAI first-party API (authoritative for ``xai/*`` models): prices in USD
  cents per 100 million tokens.
- OpenRouter API: route catalog, modalities, supported params, and rates.
- models.dev (cross-check only, never applied): USD per 1M tokens.

Validated snapshots are persisted in the dedicated global catalog database when
``AGENTFLOW_CONTROL_DATABASE_URL`` is configured, with the local JSON snapshot as a
development/rollout fallback. The database is intentionally separate from
tenant databases because this catalog is process-global.

For code-owned models, identity/display/capability fields stay code-owned and
only validated facts are overlaid. Newly discovered LiteLLM models become
eligible from the same live set after passing the AgentFlow runtime contract;
they do not need a code release or static registry entry. A snapshot that fails
validation is discarded and the previous snapshot is retained for diagnostics,
but catalog endpoints are gated until a successful live refresh verifies the
model set. Before the first successful live or persisted snapshot, catalog
endpoints stay empty rather than exposing an unverified static model list.
"""

import asyncio
import contextlib
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from decimal import Decimal
from functools import cache
import hashlib
import json
import math
import os
from pathlib import Path
import re
from typing import TYPE_CHECKING, Any, NamedTuple, cast

import httpx

from config import settings as config_settings
from framework.billing.bedrock_price_list import (
    AWS_BEDROCK_RATE_CARD_SOURCE,
    BedrockImportedRate,
    BedrockPriceListError,
    BedrockPriceListSnapshot,
    fetch_bedrock_price_list,
)
from framework.billing.pricing import PRICING_VERSION
from framework.billing.published_pricing_sources import (
    ANTHROPIC_PRICING_URL,
    GOOGLE_PRICING_URL,
    OPENAI_MODEL_PRICING_URL,
    XAI_TTS_PRICING_URL,
    XAI_TTS_UNIT_PRICE,
)
from framework.llm.model_registry import (
    GEMINI_REASONING_EFFORTS,
    NO_REASONING_CONTROLS,
    REASONING_EFFORT_VALUES,
    SAMPLING_PARAMETER_NAMES,
    TEXT_VERBOSITY_VALUES,
    ModelSpec,
    RateTable,
    ReasoningCapabilities,
    SamplingParameter,
    ServiceTierRateTables,
    canonical_rate_string,
    get_canonical_model_id,
    get_code_model_spec,
    get_model_category,
    get_model_id_aliases,
    get_model_spec,
    get_published_batch_rates,
    get_supported_embedding_model_ids,
    get_supported_model_ids,
    is_provider_qualified_catalog_model_id,
    normalize_rate_table,
    normalize_service_tier_rate_tables,
    set_catalog_model_specs,
    set_model_catalog_ready,
    validate_catalog_model_specs,
)
from framework.llm.provider_catalog_sources import (
    HttpClient,
    ProviderCatalogModel,
    ProviderCatalogSourceFailure,
    ProviderCatalogSourceResult,
    ProviderCatalogSourceSuccess,
    refresh_http_provider_catalogs,
)
from framework.llm.provider_ids import OPENROUTER_PROVIDER_ID
from framework.llm.usage_helpers import model_cost_candidates
from framework.logging.enhanced_logger import get_logger
from framework.observability.metrics import safe_increment
from framework.services.secrets_manager import SecretsManagerService, resolve_platform_provider_api_key

if TYPE_CHECKING:
    from framework.billing.provider_rate_cards import ProviderRateCard

logger = get_logger()

_LITELLM_MAP_URL = "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json"
_LITELLM_COMMITS_URL = "https://api.github.com/repos/BerriAI/litellm/commits"
_LITELLM_MAP_PATH = "model_prices_and_context_window.json"
_XAI_MODELS_URL = "https://api.x.ai/v1/language-models"
_OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
_MODELS_DEV_URL = "https://models.dev/api.json"

_FETCH_TIMEOUT_SECONDS = 30.0
_MIN_LITELLM_MAP_ENTRIES = 1000
_MIN_OPENROUTER_MODEL_ENTRIES = 100
_MIN_XAI_MODEL_ENTRIES = 2
_MIN_PROVIDER_PARTITION_RETENTION_RATIO = 0.80
_MIN_PRICED_MODEL_COVERAGE = 0.80
_MAX_RATE_CHANGE_FACTOR = 5.0
_CROSS_CHECK_DISAGREEMENT_RATIO = 0.10
# Cache buckets a refresh may never unpublish out from under a code-pinned rate.
# Unlike input/output, a null here does not make the model unpriced — it silently
# turns a published rate into a billing estimate on the next cache-using turn.
_RETAINED_CACHE_RATE_BUCKETS = ("cached", "cache_write")
# xAI prices are USD cents per 100M tokens; $/1k = value / 10_000_000.
_XAI_PRICE_DIVISOR = 10_000_000
# models.dev costs are USD per 1M tokens; $/1k = value / 1000.
_MODELS_DEV_PRICE_DIVISOR = 1000
_DISCOVERY_REJECTION_LIMIT = 100
# Schema 7 remains the only write format in the reader-first rollout. Schema 8
# reserves the additive reasoning-default and Top P constraint fields introduced
# by PR #1393. Readers accept both before any replica is allowed to publish 8.
_PERSISTED_SNAPSHOT_SCHEMA_VERSION = 7
_PERSISTED_SNAPSHOT_EXTENDED_CAPABILITIES_SCHEMA_VERSION = 8
_PERSISTED_SNAPSHOT_READABLE_SCHEMA_VERSIONS = frozenset(
    {_PERSISTED_SNAPSHOT_SCHEMA_VERSION, _PERSISTED_SNAPSHOT_EXTENDED_CAPABILITIES_SCHEMA_VERSION}
)
_PERSISTED_SNAPSHOT_MAX_BYTES = 10 * 1024 * 1024
_RATE_BUCKET_KEYS = frozenset({"input", "output", "cached", "cache_write"})
_RATE_CARD_METERS = {
    "input": "input_tokens",
    "output": "output_tokens",
    "cached": "cached_input_tokens",
    "cache_write": "cache_write_input_tokens",
}
_RATE_CARD_OPERATIONS = {
    "chat": "chat_completion",
    "embedding": "embedding",
    "rerank": "rerank",
}
_XAI_TTS_MODEL = "xai/tts"
_XAI_TTS_OPERATION = "tts"
_XAI_TTS_METER = "input_characters"
_XAI_TTS_UNIT_SIZE = Decimal("1000000")
_REVIEWED_RATE_CARD_SOURCE_VERSION = f"reviewed@{PRICING_VERSION}"
_REVIEWED_RATE_CARD_SOURCE_BY_PROVIDER = {
    "openai": OPENAI_MODEL_PRICING_URL,
    "anthropic": ANTHROPIC_PRICING_URL,
    "google": GOOGLE_PRICING_URL,
}
# Adding embedding meters changes OpenAI's immutable card, not historical
# execution prices or other providers' cards. Publish a new effective revision.
_REVIEWED_RATE_CARD_VERSION_BY_PROVIDER = {
    "openai": "2026-09-08-1",
    "anthropic": PRICING_VERSION,
    "google": PRICING_VERSION,
}
# Providers with no cache-creation operation AgentFlow can bill: Google, because
# AgentFlow never creates explicit cached-content resources, and xAI, which
# publishes cached-read discounts only. Any upstream cache-write price for these
# advertises an operation that can never occur, so it is dropped at the single
# point where rate tables are built.
_PROVIDERS_WITHOUT_CACHE_WRITE = frozenset({"google", "xai"})

_TIER_KEY_RE = re.compile(
    r"^(input_cost_per_token|output_cost_per_token|cache_read_input_token_cost"
    r"|cache_creation_input_token_cost)_above_(\d+)k_tokens$"
)
_SERVICE_TIER_KEY_SUFFIXES = {
    "batch": "batches",
    "flex": "flex",
    "priority": "priority",
}

_OVERLAY_FIELDS = (
    "cost_per_1k_tokens",
    "long_context_token_threshold",
    "long_context_cost_per_1k_tokens",
    "service_tier_cost_per_1k_tokens",
    "long_context_service_tier_cost_per_1k_tokens",
    "context_window",
    "max_tokens",
    "reasoning",
)

# Providers that bill cache creation per TTL, so their rate-card entries carry a
# ``cache_ttl`` dimension. Distinct from _PROVIDERS_WITHOUT_CACHE_WRITE, which
# says a provider has no billable cache-creation operation at all.
_ANTHROPIC_BILLED_PROVIDERS = frozenset({"anthropic", "bedrock"})
_DIRECT_INVENTORY_PREFIX = {"openai": "openai", "anthropic": "anthropic", "google": "gemini"}
_PLATFORM_INVENTORY_SOURCE_BY_MODEL_PROVIDER = {
    "openai": "openai_inventory",
    "anthropic": "anthropic_inventory",
    "gemini": "google_inventory",
    "xai": "xai",
    OPENROUTER_PROVIDER_ID: "openrouter",
}
_PLATFORM_CATALOG_CREDENTIAL_PROVIDER_ORDER = ("openai", "anthropic", "google", "xai", OPENROUTER_PROVIDER_ID)
_LITELLM_METADATA_ONLY_PROVIDERS = frozenset({"openai", "anthropic", "bedrock", "google", "xai"})
_LITELLM_DISCOVERY_PROVIDERS = frozenset({"openai", "anthropic", "gemini", "xai", "bedrock", "openrouter"})
_LITELLM_APP_PROVIDER_BY_ROUTE_PROVIDER = {"gemini": "google"}
_LITELLM_CANONICAL_PREFIX_BY_PROVIDER = {
    "openai": "openai",
    "anthropic": "anthropic",
    "gemini": "gemini",
    "xai": "xai",
    "bedrock": "bedrock",
    "openrouter": "openrouter",
}


class ModelCatalogRefreshError(Exception):
    """A refresh attempt failed; user-facing catalog lists are gated."""


class ModelCatalogDisabledError(Exception):
    """Refresh requested while MODEL_CATALOG_AUTO_REFRESH is off."""


class ModelCatalogSnapshotLoadError(Exception):
    """A persisted catalog snapshot was present but invalid/unreadable."""


@dataclass(frozen=True)
class CatalogFacts:
    """Externally sourced facts for one model.

    Base input/output rates are present for rate-bearing overlays — a model
    without external input/output rates is represented by its discovered spec
    and must use provider-reported accounting at request time. Cache buckets
    may be ``None`` when the source publishes no rate; billing then prices that
    operation at its conservative ceiling and flags the charge, instead of
    inventing a value. For the remaining, non-rate fields ``None`` means "no
    external value — inherit the code-registry value".
    """

    cost_per_1k_tokens: RateTable
    long_context_token_threshold: int | None = None
    long_context_cost_per_1k_tokens: RateTable | None = None
    service_tier_cost_per_1k_tokens: ServiceTierRateTables | None = None
    long_context_service_tier_cost_per_1k_tokens: ServiceTierRateTables | None = None
    context_window: int | None = None
    max_tokens: int | None = None
    # Provider-published capability metadata. ``None`` means the source did
    # not publish this field and the code-owned capability remains authoritative.
    reasoning: ReasoningCapabilities | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "cost_per_1k_tokens", normalize_rate_table(self.cost_per_1k_tokens))
        if isinstance(self.reasoning, dict):
            object.__setattr__(self, "reasoning", ReasoningCapabilities.from_payload(self.reasoning))
        elif self.reasoning is not None and not isinstance(self.reasoning, ReasoningCapabilities):
            raise ValueError("reasoning must be a ReasoningCapabilities object")
        if self.long_context_cost_per_1k_tokens is not None:
            object.__setattr__(
                self,
                "long_context_cost_per_1k_tokens",
                normalize_rate_table(self.long_context_cost_per_1k_tokens),
            )
        if self.service_tier_cost_per_1k_tokens is not None:
            object.__setattr__(
                self,
                "service_tier_cost_per_1k_tokens",
                normalize_service_tier_rate_tables(self.service_tier_cost_per_1k_tokens),
            )
        if self.long_context_service_tier_cost_per_1k_tokens is not None:
            object.__setattr__(
                self,
                "long_context_service_tier_cost_per_1k_tokens",
                normalize_service_tier_rate_tables(self.long_context_service_tier_cost_per_1k_tokens),
            )


@dataclass(frozen=True)
class CatalogSnapshot:
    """One validated, applied catalog refresh."""

    snapshot_id: str
    fetched_at: str
    facts: dict[str, CatalogFacts]
    provenance: dict[str, str]
    source_versions: dict[str, str] = field(default_factory=dict)
    bedrock_rates: tuple[BedrockImportedRate, ...] = ()
    bedrock_rate_source_version: str | None = None
    discovered: dict[str, ModelSpec] = field(default_factory=dict)
    available_model_ids: frozenset[str] = frozenset()
    # Non-blocking applied findings. The admin status API exposes this as
    # "warnings" for compatibility, but startup logs them at INFO.
    warnings: list[dict[str, Any]] = field(default_factory=list)
    rejected: list[dict[str, Any]] = field(default_factory=list)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _snapshot_age_seconds(fetched_at: str) -> float | None:
    try:
        fetched = datetime.fromisoformat(fetched_at).astimezone(timezone.utc)
    except ValueError:
        return None
    return max(0.0, (datetime.now(timezone.utc) - fetched).total_seconds())


def _model_catalog_snapshot_path() -> Path:
    return Path(config_settings.MODEL_CATALOG_SNAPSHOT_PATH).expanduser()


def _catalog_json_value(item: Any) -> Any:
    if isinstance(item, Decimal):
        return canonical_rate_string(item)
    if isinstance(item, dict):
        return {key: _catalog_json_value(nested) for key, nested in item.items()}
    if isinstance(item, (list, tuple, set, frozenset)):
        return [_catalog_json_value(nested) for nested in item]
    return item


def _persisted_snapshot_write_schema_version() -> int:
    schema_version = config_settings.MODEL_CATALOG_SNAPSHOT_WRITE_SCHEMA_VERSION
    if schema_version not in _PERSISTED_SNAPSHOT_READABLE_SCHEMA_VERSIONS:
        raise ValueError(f"Unsupported model catalog snapshot write schema version: {schema_version!r}")
    return schema_version


def _dataclass_payload(value: Any, *, schema_version: int | None = None) -> dict[str, Any]:
    schema_version = _persisted_snapshot_write_schema_version() if schema_version is None else schema_version
    payload = {key: _catalog_json_value(item) for key, item in asdict(value).items() if item is not None}
    if schema_version < _PERSISTED_SNAPSHOT_EXTENDED_CAPABILITIES_SCHEMA_VERSION:
        raw_reasoning = payload.get("reasoning")
        if isinstance(raw_reasoning, dict):
            raw_reasoning.pop("provider_default_effort", None)
        for field_name in ("top_p_min", "top_p_max", "top_p_max_inclusive"):
            payload.pop(field_name, None)
    if "supported_sampling_params" in payload:
        payload["supported_sampling_params"] = sorted(payload["supported_sampling_params"])
    if "supported_prompt_cache_ttls" in payload:
        payload["supported_prompt_cache_ttls"] = sorted(payload["supported_prompt_cache_ttls"])
    return payload


def _model_spec_payload(spec: ModelSpec, *, schema_version: int | None = None) -> dict[str, Any]:
    """Serialize required nullable metadata without collapsing unknown to absent."""
    payload = _dataclass_payload(spec, schema_version=schema_version)
    payload["context_window"] = spec.context_window
    payload["supports_tools"] = spec.supports_tools
    return payload


def _source_version(value: Any, *, fallback: str = "unavailable") -> str:
    """Create a stable, bounded identity for one fetched source payload."""
    if value is None:
        return fallback
    serialized = json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        default=lambda item: canonical_rate_string(item) if isinstance(item, Decimal) else repr(item),
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()[:24]


def _catalog_snapshot_id(
    source_versions: dict[str, str],
    fetched_at: str,
    *,
    schema_version: int | None = None,
) -> str:
    schema_version = _persisted_snapshot_write_schema_version() if schema_version is None else schema_version
    identity = {
        "schema_version": schema_version,
        "sources": source_versions,
        "fetched_at": fetched_at,
    }
    serialized = json.dumps(identity, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return f"catalog:{hashlib.sha256(serialized.encode('utf-8')).hexdigest()[:24]}"


def _catalog_snapshot_to_payload(snapshot: CatalogSnapshot) -> dict[str, Any]:
    schema_version = _persisted_snapshot_write_schema_version()
    return {
        "schema_version": schema_version,
        "stored_at": _utc_now_iso(),
        "snapshot": {
            "snapshot_id": snapshot.snapshot_id,
            "fetched_at": snapshot.fetched_at,
            "facts": {
                model_id: _dataclass_payload(facts, schema_version=schema_version)
                for model_id, facts in snapshot.facts.items()
            },
            "provenance": snapshot.provenance,
            "source_versions": snapshot.source_versions,
            "bedrock_pricing": {
                "source_version": snapshot.bedrock_rate_source_version,
                "rates": [rate.to_payload() for rate in snapshot.bedrock_rates],
            },
            "discovered": {
                model_id: _model_spec_payload(spec, schema_version=schema_version)
                for model_id, spec in snapshot.discovered.items()
            },
            "available_model_ids": sorted(snapshot.available_model_ids),
            "warnings": snapshot.warnings,
            "rejected": snapshot.rejected,
        },
    }


def _provider_rate_cards_for_snapshot(
    snapshot: CatalogSnapshot,
    *,
    overrides: dict[str, ModelSpec],
) -> tuple["ProviderRateCard", ...]:
    """Materialize one immutable provider-global rate card per priced provider."""
    from framework.billing.provider_rate_cards import ProviderRateCard, ProviderRateEntry

    observed_at = datetime.fromisoformat(snapshot.fetched_at)
    entries_by_provider: dict[str, list[ProviderRateEntry]] = {}

    def add_rate_table(
        *,
        model_id: str,
        spec: ModelSpec,
        rates: RateTable,
        service_tier: str,
        long_context_tier: str,
    ) -> None:
        if set(rates) != _RATE_BUCKET_KEYS:
            return
        operation = _RATE_CARD_OPERATIONS[get_model_category(model_id)]
        for bucket in sorted(_RATE_BUCKET_KEYS):
            if operation == "embedding" and bucket != "input":
                continue
            rate = rates[bucket]
            if rate is None:
                # The provider or route publishes no rate for this operation.
                # A card entry here would be a made-up exact price, and an exact
                # price is precisely what a rate card asserts. Leave the bucket
                # absent: settlement prices it at its conservative ceiling and
                # records the charge as ``estimated_ceiling`` instead.
                continue
            dimensions = {
                "long_context_tier": long_context_tier,
                "service_tier": service_tier,
            }
            anthropic_ttl_billed = bucket == "cache_write" and spec.provider in _ANTHROPIC_BILLED_PROVIDERS
            if anthropic_ttl_billed:
                dimensions["cache_ttl"] = "5m"
            entries_by_provider.setdefault(spec.provider, []).append(
                ProviderRateEntry(
                    model=model_id,
                    operation=operation,
                    meter=_RATE_CARD_METERS[bucket],
                    unit="token",
                    unit_size=Decimal("1000"),
                    unit_price=rate,
                    dimensions=dimensions,
                )
            )
            if anthropic_ttl_billed and rates["input"] is not None:
                # The published cache-write rate is what proves the model
                # supports cache creation at all, which is what makes
                # Anthropic's 1-hour price an exact 2x input rather than a guess.
                entries_by_provider[spec.provider].append(
                    ProviderRateEntry(
                        model=model_id,
                        operation=operation,
                        meter=_RATE_CARD_METERS[bucket],
                        unit="token",
                        unit_size=Decimal("1000"),
                        unit_price=rates["input"] * 2,
                        dimensions={**dimensions, "cache_ttl": "1h"},
                    )
                )

    for model_id in sorted({*snapshot.available_model_ids, *get_supported_embedding_model_ids()}):
        if model_id in snapshot.discovered:
            spec = snapshot.discovered[model_id]
        else:
            spec = overrides.get(model_id) or get_model_spec(model_id)
            if spec is None:
                continue
        if spec.provider == "bedrock" or spec.cost_per_1k_tokens is None:
            continue

        add_rate_table(
            model_id=model_id,
            spec=spec,
            rates=spec.cost_per_1k_tokens,
            service_tier="default",
            long_context_tier="standard",
        )
        for service_tier, rates in sorted((spec.service_tier_cost_per_1k_tokens or {}).items()):
            add_rate_table(
                model_id=model_id,
                spec=spec,
                rates=rates,
                service_tier=service_tier,
                long_context_tier="standard",
            )
        batch_rates, long_batch_rates = (
            (None, None)
            if model_id in snapshot.discovered or get_model_category(model_id) != "chat"
            else get_published_batch_rates(model_id)
        )
        if batch_rates is not None and "batch" not in (spec.service_tier_cost_per_1k_tokens or {}):
            add_rate_table(
                model_id=model_id,
                spec=spec,
                rates=batch_rates,
                service_tier="batch",
                long_context_tier="standard",
            )
        if spec.long_context_token_threshold is None or spec.long_context_cost_per_1k_tokens is None:
            continue
        long_context_tier = f"above_{spec.long_context_token_threshold}_tokens"
        add_rate_table(
            model_id=model_id,
            spec=spec,
            rates=spec.long_context_cost_per_1k_tokens,
            service_tier="default",
            long_context_tier=long_context_tier,
        )
        for service_tier, rates in sorted((spec.long_context_service_tier_cost_per_1k_tokens or {}).items()):
            add_rate_table(
                model_id=model_id,
                spec=spec,
                rates=rates,
                service_tier=service_tier,
                long_context_tier=long_context_tier,
            )
        if long_batch_rates is not None and "batch" not in (spec.long_context_service_tier_cost_per_1k_tokens or {}):
            add_rate_table(
                model_id=model_id,
                spec=spec,
                rates=long_batch_rates,
                service_tier="batch",
                long_context_tier=long_context_tier,
            )

    if snapshot.bedrock_rates:
        if not snapshot.bedrock_rate_source_version:
            raise ValueError("Bedrock imported rates omitted their AWS source version")
        validated_bedrock_pricing = BedrockPriceListSnapshot(
            source_version=snapshot.bedrock_rate_source_version,
            rates=snapshot.bedrock_rates,
        )
        entries_by_provider["bedrock"] = [
            ProviderRateEntry(
                model=rate.model,
                operation="chat_completion",
                meter=rate.meter,
                unit="token",
                unit_size=Decimal("1000000"),
                unit_price=rate.unit_price_per_million,
                dimensions={
                    "long_context_tier": "standard",
                    "routing_type": rate.routing_type,
                    "service_tier": rate.service_tier,
                    "source_region": rate.source_region,
                    **({"cache_ttl": rate.cache_ttl} if rate.cache_ttl is not None else {}),
                },
            )
            for rate in validated_bedrock_pricing.rates
        ]

    if xai_entries := entries_by_provider.get("xai"):
        xai_entries.append(
            ProviderRateEntry(
                model=_XAI_TTS_MODEL,
                operation=_XAI_TTS_OPERATION,
                meter=_XAI_TTS_METER,
                unit="character",
                unit_size=_XAI_TTS_UNIT_SIZE,
                unit_price=XAI_TTS_UNIT_PRICE,
                dimensions={},
            )
        )

    cards: list[ProviderRateCard] = []
    for provider, entries in sorted(entries_by_provider.items()):
        if provider == "bedrock":
            source = AWS_BEDROCK_RATE_CARD_SOURCE
            source_version = cast(str, snapshot.bedrock_rate_source_version)
            publication_date = source_version.removeprefix("AmazonBedrockFoundationModels@").split(";", 1)[0]
            effective_from = datetime.fromisoformat(publication_date).replace(tzinfo=timezone.utc)
        elif provider in _REVIEWED_RATE_CARD_SOURCE_BY_PROVIDER:
            # The rates are code-owned reviewed literals; the published pricing
            # page is the document they were reviewed against, not a live feed.
            source = _REVIEWED_RATE_CARD_SOURCE_BY_PROVIDER[provider]
            reviewed_version = _REVIEWED_RATE_CARD_VERSION_BY_PROVIDER[provider]
            source_version = f"reviewed@{reviewed_version}"
            effective_from = datetime.fromisoformat(reviewed_version[:10]).replace(tzinfo=timezone.utc)
        elif provider == "openrouter":
            source = _OPENROUTER_MODELS_URL
            source_version = f"{snapshot.source_versions['openrouter']}@{snapshot.fetched_at}"
            effective_from = observed_at
        elif provider == "xai":
            source = f"{_XAI_MODELS_URL} + {XAI_TTS_PRICING_URL}"
            xai_source_version = snapshot.source_versions.get("xai", "unavailable")
            if xai_source_version == "unavailable":
                continue
            source_version = f"{xai_source_version}@{snapshot.fetched_at};tts:{_REVIEWED_RATE_CARD_SOURCE_VERSION}"
            effective_from = observed_at
        else:
            raise ValueError(f"Provider {provider!r} has no authoritative provider pricing source")

        provisional = ProviderRateCard(
            rate_card_id="provider-rate-card:pending",
            billing_scope_id=None,
            provider=provider,
            source=source,
            source_version=source_version,
            currency="USD",
            effective_from=effective_from,
            entries=tuple(entries),
        )
        cards.append(
            ProviderRateCard(
                rate_card_id=f"provider-rate-card:{provider}:{provisional.digest[:24]}",
                billing_scope_id=provisional.billing_scope_id,
                provider=provisional.provider,
                source=provisional.source,
                source_version=provisional.source_version,
                currency=provisional.currency,
                effective_from=provisional.effective_from,
                entries=provisional.entries,
            )
        )
    return tuple(cards)


def _require_mapping(value: Any, *, field_name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ModelCatalogSnapshotLoadError(f"Persisted model catalog field {field_name!r} must be an object")
    return value


def _require_string_keyed_mapping(value: Any, *, field_name: str) -> dict[str, Any]:
    mapping = _require_mapping(value, field_name=field_name)
    invalid_keys = [key for key in mapping if not isinstance(key, str)]
    if invalid_keys:
        raise ModelCatalogSnapshotLoadError(f"Persisted model catalog field {field_name!r} has non-string keys")
    return mapping


def _require_string_value_mapping(value: Any, *, field_name: str) -> dict[str, str]:
    mapping = _require_string_keyed_mapping(value, field_name=field_name)
    invalid_values = [
        key for key, item in mapping.items() if not isinstance(item, str) or not item or item != item.strip()
    ]
    if invalid_values:
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog field {field_name!r} must map strings to non-empty exact strings"
        )
    return dict(mapping)


def _require_finding_list(value: Any, *, field_name: str) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise ModelCatalogSnapshotLoadError(f"Persisted model catalog field {field_name!r} must be a list")
    for item in value:
        if not isinstance(item, dict):
            raise ModelCatalogSnapshotLoadError(f"Persisted model catalog field {field_name!r} must contain objects")
        for key in ("model", "field", "kind"):
            raw = item.get(key)
            if not isinstance(raw, str) or not raw or raw != raw.strip():
                raise ModelCatalogSnapshotLoadError(
                    f"Persisted model catalog field {field_name!r} has invalid finding {key!r}"
                )
        for key in ("source", "reason"):
            raw = item.get(key)
            if raw is not None and (not isinstance(raw, str) or not raw or raw != raw.strip()):
                raise ModelCatalogSnapshotLoadError(
                    f"Persisted model catalog field {field_name!r} has invalid finding {key!r}"
                )
    return value


def _finite_number_is_valid(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)


def _exact_rate_is_valid(value: Any) -> bool:
    """A published rate is an exact, finite, non-negative Decimal."""
    return isinstance(value, Decimal) and value.is_finite() and value >= 0


def _rate_table_is_valid(value: Any) -> bool:
    """A rate table states all four buckets; ``None`` is the unpublished signal.

    Every table is built by ``_rate_table``, so an absent key is a malformed
    table rather than a second way of saying "unpublished" — which matters
    because billing fails closed on ``None`` and would otherwise have two
    spellings to distinguish.
    """
    if not isinstance(value, dict) or set(value) != _RATE_BUCKET_KEYS:
        return False
    if not all(_exact_rate_is_valid(value[key]) for key in ("input", "output")):
        return False
    return all(value[key] is None or _exact_rate_is_valid(value[key]) for key in ("cached", "cache_write"))


def _service_tier_table_is_valid(value: Any) -> bool:
    if value is None:
        return True
    if not isinstance(value, dict):
        return False
    return all(
        isinstance(tier, str) and bool(tier) and tier.strip() == tier and _rate_table_is_valid(rates)
        for tier, rates in value.items()
    )


def _optional_positive_int_is_valid(value: Any) -> bool:
    return value is None or (type(value) is int and value > 0)


def _number_is_valid(value: Any) -> bool:
    return _finite_number_is_valid(value)


def _validate_catalog_facts_from_payload(facts: CatalogFacts, *, model_id: str) -> None:
    if not _rate_table_is_valid(facts.cost_per_1k_tokens):
        raise ModelCatalogSnapshotLoadError(f"Persisted model catalog facts for {model_id!r} have invalid base rates")
    if facts.long_context_cost_per_1k_tokens is not None and not _rate_table_is_valid(
        facts.long_context_cost_per_1k_tokens
    ):
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog facts for {model_id!r} have invalid long-context rates"
        )
    if not _service_tier_table_is_valid(facts.service_tier_cost_per_1k_tokens):
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog facts for {model_id!r} have invalid service-tier rates"
        )
    if not _service_tier_table_is_valid(facts.long_context_service_tier_cost_per_1k_tokens):
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog facts for {model_id!r} have invalid long-context service-tier rates"
        )
    if not _optional_positive_int_is_valid(facts.long_context_token_threshold):
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog facts for {model_id!r} have invalid long-context threshold"
        )
    if not _optional_positive_int_is_valid(facts.context_window):
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog facts for {model_id!r} have invalid context window"
        )
    if not _optional_positive_int_is_valid(facts.max_tokens):
        raise ModelCatalogSnapshotLoadError(f"Persisted model catalog facts for {model_id!r} have invalid max tokens")
    if facts.reasoning is not None and not isinstance(facts.reasoning, ReasoningCapabilities):
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog facts for {model_id!r} have invalid reasoning capabilities"
        )


def _catalog_facts_from_payload(value: Any, *, model_id: str) -> CatalogFacts:
    payload = _require_mapping(value, field_name=f"facts.{model_id}")
    payload = dict(payload)
    raw_reasoning = payload.get("reasoning")
    if raw_reasoning is not None:
        if not isinstance(raw_reasoning, dict):
            raise ModelCatalogSnapshotLoadError(
                f"Persisted model catalog facts for {model_id!r} have invalid reasoning capabilities"
            )
        try:
            payload["reasoning"] = ReasoningCapabilities.from_payload(raw_reasoning)
        except (TypeError, ValueError) as exc:
            raise ModelCatalogSnapshotLoadError(
                f"Persisted model catalog facts for {model_id!r} have invalid reasoning capabilities"
            ) from exc
    try:
        facts = CatalogFacts(**payload)
    except ValueError as exc:
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog facts for {model_id!r} have invalid base rates"
        ) from exc
    except TypeError as exc:
        raise ModelCatalogSnapshotLoadError(f"Persisted model catalog facts for {model_id!r} are invalid") from exc
    _validate_catalog_facts_from_payload(facts, model_id=model_id)
    return facts


def _require_exact_string_list(value: Any, *, field_name: str) -> list[str]:
    if not isinstance(value, list) or any(
        not isinstance(item, str) or not item or item != item.strip() for item in value
    ):
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog field {field_name!r} must contain non-empty exact strings"
        )
    if len(value) != len(set(value)):
        raise ModelCatalogSnapshotLoadError(f"Persisted model catalog field {field_name!r} must not contain duplicates")
    return value


def _string_tuple_is_valid(value: Any) -> bool:
    return value is None or isinstance(value, tuple) and all(isinstance(item, str) for item in value)


def _validate_discovered_spec_from_payload(spec: ModelSpec, *, model_id: str) -> None:
    if not isinstance(spec.name, str) or not spec.name.strip():
        raise ModelCatalogSnapshotLoadError(f"Persisted model catalog spec for {model_id!r} has invalid name")
    if not _optional_positive_int_is_valid(spec.context_window):
        raise ModelCatalogSnapshotLoadError(f"Persisted model catalog spec for {model_id!r} has invalid context window")
    if not isinstance(spec.provider, str) or not spec.provider or spec.provider != spec.provider.strip():
        raise ModelCatalogSnapshotLoadError(f"Persisted model catalog spec for {model_id!r} has invalid provider")
    if not isinstance(spec.description, str):
        raise ModelCatalogSnapshotLoadError(f"Persisted model catalog spec for {model_id!r} has invalid description")
    if spec.cost_per_1k_tokens is not None and not _rate_table_is_valid(spec.cost_per_1k_tokens):
        raise ModelCatalogSnapshotLoadError(f"Persisted model catalog spec for {model_id!r} has invalid base rates")
    if spec.long_context_cost_per_1k_tokens is not None and not _rate_table_is_valid(
        spec.long_context_cost_per_1k_tokens
    ):
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog spec for {model_id!r} has invalid long-context rates"
        )
    if not _service_tier_table_is_valid(spec.service_tier_cost_per_1k_tokens):
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog spec for {model_id!r} has invalid service-tier rates"
        )
    if not _service_tier_table_is_valid(spec.long_context_service_tier_cost_per_1k_tokens):
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog spec for {model_id!r} has invalid long-context service-tier rates"
        )
    if not _optional_positive_int_is_valid(spec.long_context_token_threshold):
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog spec for {model_id!r} has invalid long-context threshold"
        )
    if not _optional_positive_int_is_valid(spec.max_tokens):
        raise ModelCatalogSnapshotLoadError(f"Persisted model catalog spec for {model_id!r} has invalid max tokens")
    if (
        not all(
            _number_is_valid(value) for value in (spec.min_temperature, spec.default_temperature, spec.max_temperature)
        )
        or not spec.min_temperature <= spec.default_temperature <= spec.max_temperature
    ):
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog spec for {model_id!r} has invalid temperature bounds"
        )
    if spec.supports_tools is not None and not isinstance(spec.supports_tools, bool):
        raise ModelCatalogSnapshotLoadError(f"Persisted model catalog spec for {model_id!r} has invalid tool flag")
    if any(
        not isinstance(value, bool)
        for value in (
            spec.supports_vision,
            spec.supports_json_schema_response_format,
            spec.supports_prompt_caching,
        )
    ):
        raise ModelCatalogSnapshotLoadError(f"Persisted model catalog spec for {model_id!r} has invalid bool flags")
    if not isinstance(spec.supported_sampling_params, frozenset) or not all(
        isinstance(item, str) and item in SAMPLING_PARAMETER_NAMES for item in spec.supported_sampling_params
    ):
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog spec for {model_id!r} has invalid supported_sampling_params"
        )
    if not isinstance(spec.supported_prompt_cache_ttls, frozenset) or not spec.supported_prompt_cache_ttls <= {
        "5m",
        "1h",
    }:
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog spec for {model_id!r} has invalid supported_prompt_cache_ttls"
        )
    if not isinstance(spec.reasoning, ReasoningCapabilities):
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog spec for {model_id!r} has invalid reasoning capabilities"
        )
    if not _string_tuple_is_valid(spec.supported_text_verbosity):
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog spec for {model_id!r} has invalid supported_text_verbosity"
        )
    if spec.thinking_mechanism not in {None, "budget", "adaptive"}:
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog spec for {model_id!r} has invalid thinking mechanism"
        )
    if not isinstance(spec.released_at, str) or not spec.released_at or spec.released_at != spec.released_at.strip():
        raise ModelCatalogSnapshotLoadError(f"Persisted model catalog spec for {model_id!r} has invalid release date")
    try:
        datetime.fromisoformat(spec.released_at)
    except ValueError as exc:
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog spec for {model_id!r} has invalid release date"
        ) from exc
    if (
        not isinstance(spec.catalog_source, str)
        or not spec.catalog_source
        or spec.catalog_source != spec.catalog_source.strip()
    ):
        raise ModelCatalogSnapshotLoadError(f"Persisted model catalog spec for {model_id!r} has invalid catalog source")
    if spec.catalog_discovered_at is not None and (
        not isinstance(spec.catalog_discovered_at, str)
        or not spec.catalog_discovered_at
        or spec.catalog_discovered_at != spec.catalog_discovered_at.strip()
    ):
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog spec for {model_id!r} has invalid discovery timestamp"
        )


def _model_spec_from_payload(value: Any, *, model_id: str) -> ModelSpec:
    payload = _require_mapping(value, field_name=f"discovered.{model_id}")
    spec_payload = dict(payload)
    for capability_field in ("supports_tools", "supported_sampling_params", "reasoning"):
        if capability_field not in spec_payload:
            raise ModelCatalogSnapshotLoadError(
                f"Persisted model catalog spec for {model_id!r} is missing {capability_field}"
            )
    raw_sampling_params = spec_payload["supported_sampling_params"]
    if not isinstance(raw_sampling_params, list) or any(
        not isinstance(item, str) or item not in SAMPLING_PARAMETER_NAMES for item in raw_sampling_params
    ):
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog spec for {model_id!r} has invalid supported_sampling_params"
        )
    spec_payload["supported_sampling_params"] = frozenset(raw_sampling_params)
    raw_reasoning = spec_payload["reasoning"]
    if not isinstance(raw_reasoning, dict):
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog spec for {model_id!r} has invalid reasoning capabilities"
        )
    try:
        spec_payload["reasoning"] = ReasoningCapabilities.from_payload(raw_reasoning)
    except (TypeError, ValueError) as exc:
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog spec for {model_id!r} has invalid reasoning capabilities"
        ) from exc
    raw_cache_ttls = spec_payload.get("supported_prompt_cache_ttls", [])
    if not isinstance(raw_cache_ttls, list) or any(ttl not in {"5m", "1h"} for ttl in raw_cache_ttls):
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog spec for {model_id!r} has invalid supported_prompt_cache_ttls"
        )
    spec_payload["supported_prompt_cache_ttls"] = frozenset(raw_cache_ttls)
    verbosity = spec_payload.get("supported_text_verbosity")
    if verbosity is not None:
        if not isinstance(verbosity, (list, tuple)) or any(not isinstance(item, str) for item in verbosity):
            raise ModelCatalogSnapshotLoadError(
                f"Persisted model catalog spec for {model_id!r} has invalid supported_text_verbosity"
            )
        spec_payload["supported_text_verbosity"] = tuple(verbosity)
    try:
        spec = ModelSpec(**spec_payload)
    except ValueError as exc:
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog spec for {model_id!r} has invalid rate metadata"
        ) from exc
    except TypeError as exc:
        raise ModelCatalogSnapshotLoadError(f"Persisted model catalog spec for {model_id!r} is invalid") from exc
    _validate_discovered_spec_from_payload(spec, model_id=model_id)
    return spec


def _catalog_snapshot_from_payload(payload: Any) -> CatalogSnapshot:
    root = _require_mapping(payload, field_name="root")
    schema_version = root.get("schema_version")
    if (
        isinstance(schema_version, bool)
        or not isinstance(schema_version, int)
        or schema_version not in _PERSISTED_SNAPSHOT_READABLE_SCHEMA_VERSIONS
    ):
        raise ModelCatalogSnapshotLoadError("Persisted model catalog snapshot schema version is unsupported")

    snapshot_payload = _require_mapping(root.get("snapshot"), field_name="snapshot")
    snapshot_id = snapshot_payload.get("snapshot_id")
    fetched_at = snapshot_payload.get("fetched_at")
    if not isinstance(snapshot_id, str) or not snapshot_id or snapshot_id.strip() != snapshot_id:
        raise ModelCatalogSnapshotLoadError("Persisted model catalog snapshot_id must be a non-empty string")
    if not isinstance(fetched_at, str) or not fetched_at or fetched_at.strip() != fetched_at:
        raise ModelCatalogSnapshotLoadError("Persisted model catalog fetched_at must be a non-empty string")
    try:
        datetime.fromisoformat(fetched_at)
    except ValueError as exc:
        raise ModelCatalogSnapshotLoadError("Persisted model catalog fetched_at must be an ISO timestamp") from exc

    raw_facts = _require_string_keyed_mapping(snapshot_payload.get("facts"), field_name="facts")
    unknown_fact_ids = sorted(set(raw_facts) - set(get_supported_model_ids()))
    if unknown_fact_ids:
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog facts reference unknown code-owned model ids: {', '.join(unknown_fact_ids)}"
        )
    raw_discovered = _require_string_keyed_mapping(snapshot_payload.get("discovered"), field_name="discovered")
    source_versions = _require_string_value_mapping(
        snapshot_payload.get("source_versions"), field_name="source_versions"
    )
    if not source_versions:
        raise ModelCatalogSnapshotLoadError("Persisted model catalog source_versions must not be empty")
    bedrock_pricing = _require_mapping(snapshot_payload.get("bedrock_pricing"), field_name="bedrock_pricing")
    bedrock_rate_source_version = bedrock_pricing.get("source_version")
    raw_bedrock_rates = bedrock_pricing.get("rates")
    if bedrock_rate_source_version is not None and (
        not isinstance(bedrock_rate_source_version, str)
        or not bedrock_rate_source_version
        or bedrock_rate_source_version != bedrock_rate_source_version.strip()
    ):
        raise ModelCatalogSnapshotLoadError("Persisted Bedrock pricing source_version is invalid")
    if not isinstance(raw_bedrock_rates, list) or any(not isinstance(rate, dict) for rate in raw_bedrock_rates):
        raise ModelCatalogSnapshotLoadError("Persisted Bedrock pricing rates must be a list of objects")
    try:
        bedrock_rates = tuple(BedrockImportedRate.from_payload(rate) for rate in raw_bedrock_rates)
    except BedrockPriceListError as exc:
        raise ModelCatalogSnapshotLoadError(f"Persisted Bedrock pricing is invalid: {exc}") from exc
    if bool(bedrock_rates) != bool(bedrock_rate_source_version):
        raise ModelCatalogSnapshotLoadError("Persisted Bedrock rates and source_version must be present together")
    if bedrock_rates:
        try:
            validated_bedrock_pricing = BedrockPriceListSnapshot(
                source_version=cast(str, bedrock_rate_source_version),
                rates=bedrock_rates,
            )
        except BedrockPriceListError as exc:
            raise ModelCatalogSnapshotLoadError(f"Persisted Bedrock pricing is invalid: {exc}") from exc
        bedrock_rates = validated_bedrock_pricing.rates
    raw_provenance = _require_string_value_mapping(snapshot_payload.get("provenance"), field_name="provenance")
    known_provenance_ids = set(get_supported_model_ids()) | set(raw_discovered)
    unknown_provenance_ids = sorted(set(raw_provenance) - known_provenance_ids)
    if unknown_provenance_ids:
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog provenance references unknown model ids: {', '.join(unknown_provenance_ids)}"
        )
    missing_provenance_ids = sorted((set(raw_facts) | set(raw_discovered)) - set(raw_provenance))
    if missing_provenance_ids:
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog facts are missing provenance entries: {', '.join(missing_provenance_ids)}"
        )
    available_model_ids = _require_exact_string_list(
        snapshot_payload.get("available_model_ids"),
        field_name="available_model_ids",
    )
    invalid_available_ids = sorted(
        model_id
        for model_id in available_model_ids
        if not is_provider_qualified_catalog_model_id(model_id)
        or (get_canonical_model_id(model_id) is not None and get_canonical_model_id(model_id) != model_id)
    )
    if invalid_available_ids:
        raise ModelCatalogSnapshotLoadError(
            "Persisted model catalog available_model_ids must contain provider-qualified ids: "
            f"{', '.join(invalid_available_ids)}"
        )
    unsupported_available_ids = sorted(
        set(available_model_ids) - (set(get_supported_model_ids()) | set(raw_discovered))
    )
    if unsupported_available_ids:
        raise ModelCatalogSnapshotLoadError(
            "Persisted model catalog available_model_ids reference unknown models: "
            f"{', '.join(unsupported_available_ids)}"
        )
    unavailable_discovered_ids = sorted(set(raw_discovered) - set(available_model_ids))
    if unavailable_discovered_ids:
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog discovered models must all be available: {', '.join(unavailable_discovered_ids)}"
        )
    expected_snapshot_id = _catalog_snapshot_id(
        source_versions,
        fetched_at,
        schema_version=schema_version,
    )
    if snapshot_id != expected_snapshot_id:
        raise ModelCatalogSnapshotLoadError("Persisted model catalog snapshot_id does not match source_versions")
    warnings = _require_finding_list(snapshot_payload.get("warnings"), field_name="warnings")
    rejected = _require_finding_list(snapshot_payload.get("rejected"), field_name="rejected")

    return CatalogSnapshot(
        snapshot_id=snapshot_id,
        fetched_at=fetched_at,
        facts={
            model_id: _catalog_facts_from_payload(value, model_id=model_id) for model_id, value in raw_facts.items()
        },
        provenance=raw_provenance,
        source_versions=source_versions,
        bedrock_rates=bedrock_rates,
        bedrock_rate_source_version=bedrock_rate_source_version,
        discovered={
            model_id: _model_spec_from_payload(value, model_id=model_id) for model_id, value in raw_discovered.items()
        },
        available_model_ids=frozenset(available_model_ids),
        warnings=warnings,
        rejected=rejected,
    )


def _read_persisted_catalog_snapshot() -> CatalogSnapshot | None:
    path = _model_catalog_snapshot_path()
    if not path.exists():
        return None
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise ModelCatalogSnapshotLoadError(f"Persisted model catalog snapshot at {path} could not be statted") from exc
    if size > _PERSISTED_SNAPSHOT_MAX_BYTES:
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog snapshot at {path} is too large "
            f"({size} bytes > {_PERSISTED_SNAPSHOT_MAX_BYTES} bytes)"
        )
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ModelCatalogSnapshotLoadError(f"Persisted model catalog snapshot at {path} could not be read") from exc
    return _catalog_snapshot_from_payload(payload)


def _write_persisted_catalog_snapshot(snapshot: CatalogSnapshot) -> Path:
    path = _model_catalog_snapshot_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = _catalog_snapshot_to_payload(snapshot)
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp_path.write_text(encoded, encoding="utf-8")
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            with contextlib.suppress(OSError):
                tmp_path.unlink()
    return path


def _per_1k(value: Any) -> Decimal | None:
    """Convert a per-token USD rate to per-1k; None for missing/non-numeric."""
    if isinstance(value, bool) or not isinstance(value, (Decimal, str, int, float)):
        return None
    try:
        rate = value if isinstance(value, Decimal) else Decimal(str(value))
    except (ValueError, ArithmeticError):
        return None
    if not rate.is_finite() or rate < 0:
        return None
    return rate * Decimal(1000)


def _decimal_per_1k(value: Any) -> Decimal | None:
    """Convert OpenRouter string per-token USD rates to per-1k."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        rate = Decimal(text)
    except ArithmeticError:
        return None
    if not rate.is_finite() or rate < 0:
        return None
    return rate * Decimal(1000)


def _xai_per_1k(value: Any) -> Decimal | None:
    """Convert an xAI cents-per-100M-tokens price to USD per 1k tokens."""
    if isinstance(value, bool) or not isinstance(value, (Decimal, int, float)):
        return None
    try:
        rate = value if isinstance(value, Decimal) else Decimal(str(value))
    except (ValueError, ArithmeticError):
        return None
    if not rate.is_finite() or rate < 0:
        return None
    return rate / Decimal(_XAI_PRICE_DIVISOR)


def _rate_table(
    *,
    provider: str,
    input_rate: Decimal,
    output_rate: Decimal,
    cached: Decimal | None,
    cache_write: Decimal | None,
) -> RateTable:
    """Build the one canonical four-bucket rate table.

    Every rate table this module produces goes through here, so the rule that a
    provider without a usable cache-creation operation never carries a
    cache-write rate is stated once.
    """
    return {
        "input": input_rate,
        "output": output_rate,
        "cached": cached,
        "cache_write": None if provider in _PROVIDERS_WITHOUT_CACHE_WRITE else cache_write,
    }


def _positive_int(value: Any) -> int | None:
    if type(value) is int:
        return value if value > 0 else None
    if isinstance(value, float) and value.is_integer() and value > 0:
        return int(value)
    if isinstance(value, bool):
        return None
    return None


def _optional_bool(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _catalog_date(fetched_at: str) -> str:
    return datetime.fromisoformat(fetched_at).date().isoformat()


def _date_from_unix_timestamp(value: Any) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return datetime.fromtimestamp(float(value), timezone.utc).date().isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def _as_string_set(value: Any) -> set[str]:
    if not isinstance(value, list):
        return set()
    return {item for item in value if isinstance(item, str)}


def _sampling_params_from_source(
    value: Any,
    *,
    source: str,
    model: str,
    source_field: str,
    warnings: list[dict[str, Any]],
) -> frozenset[SamplingParameter]:
    """Derive sampling support from an explicit provider parameter list.

    A missing or malformed source list is a source-quality warning, not a
    third capability state: every configurable sampling parameter is disabled.
    A valid list contributes only exact membership for known sampling fields.
    """
    if value is None:
        _record_discovery_warning(
            warnings,
            source=source,
            model=model,
            field="supported_sampling_params",
            kind="missing_capability_metadata",
            reason=f"source field {source_field!r} is missing; sampling parameters are disabled",
        )
        return frozenset()
    if not isinstance(value, list) or any(
        not isinstance(item, str) or not item or item != item.strip() for item in value
    ):
        _record_discovery_warning(
            warnings,
            source=source,
            model=model,
            field="supported_sampling_params",
            kind="invalid_capability_metadata",
            reason=f"{source_field!r} must be a list of non-empty strings; sampling parameters disabled",
        )
        return frozenset()
    return frozenset(item for item in value if item in SAMPLING_PARAMETER_NAMES)


def _display_name_from_model_id(model_id: str) -> str:
    bare = model_id.rsplit("/", 1)[-1]
    return bare.replace("-", " ").replace("_", " ").title()


def _record_discovery_rejection(
    rejected: list[dict[str, Any]],
    *,
    source: str,
    model: str,
    kind: str,
    reason: str,
) -> None:
    safe_increment("model_catalog.discovery_rejected", tags=[f"source:{source}", f"kind:{kind}"])
    if len(rejected) >= _DISCOVERY_REJECTION_LIMIT:
        return
    rejected.append(
        {
            "model": model,
            "source": source,
            "kind": kind,
            "field": "discovered",
            "reason": reason,
        }
    )


def _record_discovery_warning(
    warnings: list[dict[str, Any]],
    *,
    source: str,
    model: str,
    field: str,
    kind: str,
    reason: str,
) -> None:
    safe_increment("model_catalog.warning", tags=[f"source:{source}", f"kind:{kind}"])
    if len(warnings) >= _DISCOVERY_REJECTION_LIMIT:
        return
    warnings.append(
        {
            "model": model,
            "source": source,
            "field": field,
            "kind": kind,
            "reason": reason,
        }
    )


def _temperature_bounds_for_provider(app_provider: str) -> tuple[float, float, float]:
    if app_provider in {"anthropic", "bedrock", "google"}:
        return 0.7, 0.0, 1.0
    return 0.7, 0.0, 2.0


def _reasoning_capabilities_for_discovered_model(app_provider: str, entry: dict[str, Any]) -> ReasoningCapabilities:
    """Capabilities for a discovered direct-provider route.

    A provider we have no published effort allowlist for declares no reasoning
    controls, which is a fact about our metadata, not a guess about the model.
    """
    if entry.get("supports_reasoning") is not True:
        return NO_REASONING_CONTROLS
    if app_provider == "google":
        return ReasoningCapabilities.from_supported_efforts(list(GEMINI_REASONING_EFFORTS))
    if app_provider in {"openai", "xai"}:
        efforts = ["none", "low", "medium", "high"]
        if entry.get("supports_xhigh_reasoning_effort") is True:
            efforts.append("xhigh")
        return ReasoningCapabilities.from_supported_efforts(efforts)
    return NO_REASONING_CONTROLS


def _text_verbosity_for_params(params: set[str]) -> tuple[str, ...] | None:
    return TEXT_VERBOSITY_VALUES if "verbosity" in params else None


def _openrouter_reasoning_capabilities(entry: dict[str, Any]) -> ReasoningCapabilities:
    """Parse OpenRouter reasoning metadata without collapsing presence states."""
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
        supported_efforts = tuple(raw_efforts)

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


def _canonical_litellm_discovery_id(raw_model_id: str, route_provider: str) -> str | None:
    prefix = _LITELLM_CANONICAL_PREFIX_BY_PROVIDER.get(route_provider)
    if prefix is None:
        return None
    if raw_model_id.startswith("ft:"):
        return None
    if raw_model_id.startswith(f"{prefix}/"):
        return raw_model_id
    if "/" in raw_model_id:
        return None
    return f"{prefix}/{raw_model_id}"


def _rates_for_discovered_litellm_model(
    entry: dict[str, Any],
    *,
    provider: str,
) -> RateTable | None:
    input_rate = _per_1k(entry.get("input_cost_per_token"))
    output_rate = _per_1k(entry.get("output_cost_per_token"))
    if input_rate is None or output_rate is None:
        return None

    return _rate_table(
        provider=provider,
        input_rate=input_rate,
        output_rate=output_rate,
        cached=_per_1k(entry.get("cache_read_input_token_cost")),
        cache_write=_per_1k(entry.get("cache_creation_input_token_cost")),
    )


def _discover_litellm_models(
    raw_map: dict[str, Any],
    *,
    fetched_at: str,
    static_model_ids: set[str],
) -> tuple[dict[str, ModelSpec], list[dict[str, Any]], list[dict[str, Any]]]:
    discovered: dict[str, ModelSpec] = {}
    rejected: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    discovered_at = _catalog_date(fetched_at)

    for raw_model_id, raw_entry in raw_map.items():
        if not isinstance(raw_model_id, str) or not isinstance(raw_entry, dict):
            continue
        route_provider = raw_entry.get("litellm_provider")
        if not isinstance(route_provider, str) or route_provider not in _LITELLM_DISCOVERY_PROVIDERS:
            continue
        canonical_id = _canonical_litellm_discovery_id(raw_model_id, route_provider)
        if canonical_id is None:
            continue
        canonical_id = get_canonical_model_id(canonical_id) or canonical_id
        if not is_provider_qualified_catalog_model_id(canonical_id):
            _record_discovery_rejection(
                rejected,
                source="litellm",
                model=canonical_id,
                kind="invalid_model_id",
                reason="model id is not an exact provider-qualified catalog id",
            )
            continue
        if canonical_id in static_model_ids:
            continue
        if not _litellm_entry_is_active(raw_entry, fetched_at=fetched_at):
            continue
        if raw_entry.get("mode") != "chat":
            continue

        app_provider = _LITELLM_APP_PROVIDER_BY_ROUTE_PROVIDER.get(route_provider, route_provider)
        # Availability and priceability are separate contracts. LiteLLM may
        # discover a routable model before a complete rate card exists; keep
        # that model visible with nullable pricing so the request/accounting
        # boundary can fail closed instead of silently deleting it. For direct
        # providers, LiteLLM is never a pricing authority even when it happens
        # to publish rates.
        if app_provider in _LITELLM_METADATA_ONLY_PROVIDERS:
            rates = None
        else:
            rates = _rates_for_discovered_litellm_model(raw_entry, provider=app_provider)
            if rates is None:
                # Here LiteLLM *is* the pricing authority, so an entry with no
                # input/output rates carries no price anyone else can supply.
                _record_discovery_rejection(
                    rejected,
                    source="litellm",
                    model=canonical_id,
                    kind="missing_price",
                    reason="model lacks required live input/output pricing facts",
                )
                continue
        context_window = _positive_int(raw_entry.get("max_input_tokens"))

        raw_params = raw_entry.get("supported_openai_params")
        params = _as_string_set(raw_params)
        supported_sampling_params = (
            frozenset()
            if raw_entry.get("supports_sampling_params") is False
            else _sampling_params_from_source(
                raw_params,
                source="litellm",
                model=canonical_id,
                source_field="supported_openai_params",
                warnings=warnings,
            )
        )
        default_temperature, min_temperature, max_temperature = _temperature_bounds_for_provider(app_provider)
        discovered[canonical_id] = ModelSpec(
            name=_display_name_from_model_id(canonical_id),
            context_window=context_window,
            provider=app_provider,
            description=f"Catalog-discovered {app_provider} chat model from LiteLLM",
            reasoning=_reasoning_capabilities_for_discovered_model(app_provider, raw_entry),
            cost_per_1k_tokens=rates,
            max_tokens=_positive_int(raw_entry.get("max_output_tokens")),
            default_temperature=default_temperature,
            min_temperature=min_temperature,
            max_temperature=max_temperature,
            supports_vision=raw_entry.get("supports_vision") is True,
            supports_tools=_optional_bool(raw_entry.get("supports_function_calling")),
            supports_json_schema_response_format=raw_entry.get("supports_response_schema") is True,
            supported_text_verbosity=_text_verbosity_for_params(params),
            supports_prompt_caching=raw_entry.get("supports_prompt_caching") is True,
            supported_sampling_params=supported_sampling_params,
            released_at=discovered_at,
            catalog_source="litellm",
            catalog_discovered_at=fetched_at,
        )

    return discovered, rejected, warnings


def _discover_xai_models(
    xai_models: list[dict[str, Any]],
    *,
    raw_map: dict[str, Any],
    fetched_at: str,
    static_model_ids: set[str],
) -> tuple[dict[str, ModelSpec], list[dict[str, Any]], list[dict[str, Any]]]:
    """Discover xAI-owned models, using LiteLLM only for missing capability metadata."""
    discovered: dict[str, ModelSpec] = {}
    rejected: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    for entry in xai_models:
        bare_id = entry.get("id")
        if not isinstance(bare_id, str) or not bare_id:
            continue
        canonical_id = f"xai/{bare_id}"
        if canonical_id in static_model_ids:
            continue
        if not is_provider_qualified_catalog_model_id(canonical_id):
            _record_discovery_rejection(
                rejected,
                source="xai",
                model=canonical_id,
                kind="invalid_model_id",
                reason="model id is not an exact provider-qualified catalog id",
            )
            continue
        litellm_entry = next(
            (
                candidate
                for key in (bare_id, canonical_id)
                if isinstance((candidate := raw_map.get(key)), dict) and candidate.get("litellm_provider") == "xai"
            ),
            {},
        )
        context_window = next(
            (
                value
                for value in (
                    _positive_int(entry.get("context_window")),
                    _positive_int(entry.get("max_input_tokens")),
                    _positive_int(litellm_entry.get("max_input_tokens")),
                )
                if value is not None
            ),
            None,
        )
        input_rate = _xai_per_1k(entry.get("prompt_text_token_price"))
        output_rate = _xai_per_1k(entry.get("completion_text_token_price"))
        cached_rate = _xai_per_1k(entry.get("cached_prompt_text_token_price"))
        rates = None
        if input_rate is not None and output_rate is not None:
            # One mechanism for "this provider publishes no cache creation":
            # _rate_table. Deriving a cache-write rate from input here would
            # advertise an exact price for an operation xAI does not sell.
            rates = _rate_table(
                provider="xai",
                input_rate=input_rate,
                output_rate=output_rate,
                cached=cached_rate,
                cache_write=None,
            )
        raw_params = litellm_entry.get("supported_openai_params")
        params = _as_string_set(raw_params)
        supported_sampling_params = (
            frozenset()
            if litellm_entry.get("supports_sampling_params") is False
            else _sampling_params_from_source(
                raw_params,
                source="litellm",
                model=canonical_id,
                source_field="supported_openai_params",
                warnings=warnings,
            )
        )
        input_modalities = _as_string_set(entry.get("input_modalities"))
        discovered[canonical_id] = ModelSpec(
            name=_display_name_from_model_id(canonical_id),
            context_window=context_window,
            provider="xai",
            description=f"Catalog-discovered xAI chat model: {bare_id}",
            reasoning=_reasoning_capabilities_for_discovered_model("xai", litellm_entry),
            cost_per_1k_tokens=rates,
            max_tokens=_positive_int(entry.get("max_output_tokens"))
            or _positive_int(litellm_entry.get("max_output_tokens")),
            default_temperature=0.7,
            min_temperature=0.0,
            max_temperature=2.0,
            supports_vision="image" in input_modalities or litellm_entry.get("supports_vision") is True,
            supports_tools=(
                _optional_bool(entry.get("supports_function_calling"))
                if "supports_function_calling" in entry
                else _optional_bool(litellm_entry.get("supports_function_calling"))
            ),
            supports_json_schema_response_format=litellm_entry.get("supports_response_schema") is True,
            supported_text_verbosity=_text_verbosity_for_params(params),
            supports_prompt_caching=cached_rate is not None,
            supported_sampling_params=supported_sampling_params,
            released_at=_date_from_unix_timestamp(entry.get("created")) or _catalog_date(fetched_at),
            catalog_source="xai",
            catalog_discovered_at=fetched_at,
        )
    return discovered, rejected, warnings


def _openrouter_modalities(entry: dict[str, Any]) -> tuple[set[str], set[str]]:
    architecture = entry.get("architecture")
    if not isinstance(architecture, dict):
        return set(), set()
    return _as_string_set(architecture.get("input_modalities")), _as_string_set(architecture.get("output_modalities"))


def _openrouter_supports_text_chat(entry: dict[str, Any]) -> bool:
    input_modalities, output_modalities = _openrouter_modalities(entry)
    return (not input_modalities or "text" in input_modalities) and (
        not output_modalities or "text" in output_modalities
    )


def _openrouter_discovered_spec(
    openrouter_model_id: str,
    entry: dict[str, Any],
    *,
    fetched_at: str,
    warnings: list[dict[str, Any]] | None = None,
    litellm_entry: dict[str, Any] | None = None,
) -> tuple[ModelSpec | None, dict[str, Any] | None]:
    input_modalities, output_modalities = _openrouter_modalities(entry)
    supports_text_chat = _openrouter_supports_text_chat(entry)

    pricing = entry.get("pricing")
    if not isinstance(pricing, dict):
        pricing = {}
    input_rate = _decimal_per_1k(pricing.get("prompt"))
    output_rate = _decimal_per_1k(pricing.get("completion"))
    cost_per_1k_tokens: RateTable | None = None
    if input_rate is not None and output_rate is not None:
        cost_per_1k_tokens = _rate_table(
            provider=OPENROUTER_PROVIDER_ID,
            input_rate=input_rate,
            output_rate=output_rate,
            cached=_decimal_per_1k(pricing.get("input_cache_read")),
            cache_write=_decimal_per_1k(pricing.get("input_cache_write")),
        )

    top_provider = entry.get("top_provider")
    if not isinstance(top_provider, dict):
        top_provider = {}
    context_window = _positive_int(entry.get("context_length")) or _positive_int(top_provider.get("context_length"))
    if context_window is None and litellm_entry is not None:
        context_window = _positive_int(litellm_entry.get("max_input_tokens"))
    raw_supported_params = entry.get("supported_parameters")
    supported_params = _as_string_set(raw_supported_params)
    supports_tools = (
        ("tools" in supported_params if isinstance(raw_supported_params, list) else None)
        if supports_text_chat
        else False
    )
    supported_sampling_params = (
        _sampling_params_from_source(
            raw_supported_params,
            source="openrouter",
            model=f"{OPENROUTER_PROVIDER_ID}/{openrouter_model_id}",
            source_field="supported_parameters",
            warnings=warnings if warnings is not None else [],
        )
        if supports_text_chat
        else frozenset()
    )
    name = entry.get("name")
    if not isinstance(name, str) or not name.strip():
        name = _display_name_from_model_id(openrouter_model_id)
    # Unparseable reasoning metadata rejects this one model, exactly like every
    # other per-model conversion failure. Letting it escape would abort the
    # whole multi-provider catalog refresh over one upstream entry.
    try:
        reasoning = _openrouter_reasoning_capabilities(entry)
    except ValueError as exc:
        return (None, {"kind": "invalid_reasoning_metadata", "reason": str(exc)})
    return (
        ModelSpec(
            name=name.strip(),
            context_window=context_window,
            provider=OPENROUTER_PROVIDER_ID,
            description=(
                f"Catalog-discovered OpenRouter chat model: {openrouter_model_id}"
                if supports_text_chat
                else f"Catalog-discovered OpenRouter non-chat model: {openrouter_model_id}"
            ),
            reasoning=reasoning,
            cost_per_1k_tokens=cost_per_1k_tokens,
            max_tokens=_positive_int(top_provider.get("max_completion_tokens"))
            or (_positive_int(litellm_entry.get("max_output_tokens")) if litellm_entry is not None else None),
            default_temperature=0.7,
            max_temperature=2.0,
            supports_vision=supports_text_chat and "image" in input_modalities,
            supports_tools=supports_tools,
            supports_json_schema_response_format=bool({"structured_outputs", "json_schema"} & supported_params),
            supported_text_verbosity=_text_verbosity_for_params(supported_params),
            supports_prompt_caching=pricing.get("input_cache_read") is not None
            or pricing.get("input_cache_write") is not None,
            supported_sampling_params=supported_sampling_params,
            released_at=_date_from_unix_timestamp(entry.get("created")) or _catalog_date(fetched_at),
            catalog_source="openrouter",
            catalog_discovered_at=fetched_at,
        ),
        None,
    )


def _find_exact_openrouter_litellm_entry(
    openrouter_model_id: str,
    raw_map: dict[str, Any],
) -> dict[str, Any] | None:
    """Find only a LiteLLM entry that explicitly describes an OpenRouter route."""
    for raw_model_id in (openrouter_model_id, f"{OPENROUTER_PROVIDER_ID}/{openrouter_model_id}"):
        entry = raw_map.get(raw_model_id)
        if isinstance(entry, dict) and entry.get("litellm_provider") == OPENROUTER_PROVIDER_ID:
            return entry
    return None


def _merge_openrouter_litellm_metadata(
    spec: ModelSpec,
    *,
    openrouter_model_id: str,
    openrouter_entry: dict[str, Any] | None = None,
    raw_map: dict[str, Any],
) -> ModelSpec:
    """Fill missing OpenRouter metadata from an exact OpenRouter LiteLLM route.

    OpenRouter remains authoritative for route identity, availability, rates,
    and capabilities it publishes. LiteLLM only enriches fields OpenRouter
    leaves absent; direct-provider LiteLLM entries are never suffix-matched or
    copied onto an OpenRouter route.
    """
    entry = _find_exact_openrouter_litellm_entry(openrouter_model_id, raw_map)
    if entry is None or entry.get("mode") not in {None, "chat"}:
        return spec

    supported_params = _as_string_set(entry.get("supported_openai_params"))
    changes: dict[str, Any] = {}
    text_verbosity = spec.supported_text_verbosity
    if text_verbosity is None:
        text_verbosity = _text_verbosity_for_params(supported_params)
        if text_verbosity is not None:
            changes["supported_text_verbosity"] = text_verbosity
    max_tokens = spec.max_tokens or _positive_int(entry.get("max_output_tokens"))
    if max_tokens != spec.max_tokens:
        changes["max_tokens"] = max_tokens

    # An absent OpenRouter capability object is unknown, not a declaration of
    # false. An exact OpenRouter LiteLLM route may fill only those unknown
    # fields; if OpenRouter publishes the field, its value remains authoritative.
    architecture = openrouter_entry.get("architecture") if openrouter_entry is not None else None
    input_modalities = architecture.get("input_modalities") if isinstance(architecture, dict) else None
    if not isinstance(input_modalities, list) or not input_modalities:
        changes["supports_vision"] = entry.get("supports_vision") is True

    openrouter_supported_params = openrouter_entry.get("supported_parameters") if openrouter_entry else None
    if spec.supports_tools is None:
        litellm_tool_support = _optional_bool(entry.get("supports_function_calling"))
        if litellm_tool_support is None and isinstance(entry.get("supported_openai_params"), list):
            litellm_tool_support = "tools" in supported_params
        if litellm_tool_support is not None:
            changes["supports_tools"] = litellm_tool_support
    if not isinstance(openrouter_supported_params, list):
        changes["supports_json_schema_response_format"] = entry.get("supports_response_schema") is True or bool(
            {"structured_outputs", "json_schema"} & supported_params
        )
        # Sampling support has no unknown state. Missing OpenRouter metadata
        # therefore stays fail-closed instead of being promoted by LiteLLM.

    pricing = openrouter_entry.get("pricing") if openrouter_entry is not None else None
    if (
        not isinstance(pricing, dict) or not (pricing.get("input_cache_read") or pricing.get("input_cache_write"))
    ) and entry.get("supports_prompt_caching") is True:
        changes["supports_prompt_caching"] = True

    if not changes:
        return spec
    return replace(
        spec,
        **changes,
        catalog_source="openrouter+litellm",
    )


def _discover_openrouter_models(
    openrouter_models: dict[str, dict[str, Any]],
    *,
    fetched_at: str,
    static_model_ids: set[str],
    litellm_map: dict[str, Any] | None = None,
) -> tuple[dict[str, ModelSpec], list[dict[str, Any]], list[dict[str, Any]]]:
    discovered: dict[str, ModelSpec] = {}
    rejected: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    for openrouter_model_id, entry in openrouter_models.items():
        canonical_id = f"{OPENROUTER_PROVIDER_ID}/{openrouter_model_id}"
        if not is_provider_qualified_catalog_model_id(canonical_id):
            _record_discovery_rejection(
                rejected,
                source="openrouter",
                model=canonical_id,
                kind="invalid_model_id",
                reason="model id is not an exact provider-qualified catalog id",
            )
            continue
        if canonical_id in static_model_ids:
            continue
        litellm_entry = (
            _find_exact_openrouter_litellm_entry(openrouter_model_id, litellm_map) if litellm_map is not None else None
        )
        spec, rejection = _openrouter_discovered_spec(
            openrouter_model_id,
            entry,
            fetched_at=fetched_at,
            warnings=warnings,
            litellm_entry=litellm_entry,
        )
        if spec is None:
            _record_discovery_rejection(
                rejected,
                source="openrouter",
                model=canonical_id,
                kind=rejection["kind"] if rejection else "invalid",
                reason=rejection["reason"] if rejection else "OpenRouter model could not be converted",
            )
            continue
        if litellm_map is not None:
            spec = _merge_openrouter_litellm_metadata(
                spec,
                openrouter_model_id=openrouter_model_id,
                openrouter_entry=entry,
                raw_map=litellm_map,
            )
        discovered[canonical_id] = spec
    return discovered, rejected, warnings


def _openrouter_available_model_ids(
    openrouter_models: dict[str, dict[str, Any]],
    *,
    fetched_at: str | None = None,
    litellm_map: dict[str, Any] | None = None,
) -> frozenset[str]:
    """Return valid exact text/chat model IDs currently published by OpenRouter.

    OpenRouter owns the existence of its route catalog. LiteLLM is an optional
    metadata source and must not make a live OpenRouter route disappear just
    because LiteLLM has not added an entry for it yet.
    """
    available: set[str] = set()
    for openrouter_model_id, entry in openrouter_models.items():
        if not isinstance(openrouter_model_id, str) or not isinstance(entry, dict):
            continue
        canonical_id = f"{OPENROUTER_PROVIDER_ID}/{openrouter_model_id}"
        litellm_entry = (
            _find_exact_openrouter_litellm_entry(openrouter_model_id, litellm_map) if litellm_map is not None else None
        )
        spec, _ = _openrouter_discovered_spec(
            openrouter_model_id,
            entry,
            fetched_at=fetched_at or _utc_now_iso(),
            warnings=[],
            litellm_entry=litellm_entry,
        )
        if is_provider_qualified_catalog_model_id(canonical_id) and spec is not None:
            available.add(canonical_id)
    return frozenset(available)


def _merge_discovered_models(
    target: dict[str, ModelSpec],
    target_rejections: list[dict[str, Any]],
    *,
    incoming: dict[str, ModelSpec],
    target_warnings: list[dict[str, Any]],
) -> None:
    for model_id, spec in incoming.items():
        if model_id in target:
            existing = target[model_id]
            if existing.supported_sampling_params != spec.supported_sampling_params:
                agreed_sampling_params = existing.supported_sampling_params & spec.supported_sampling_params
                target[model_id] = replace(existing, supported_sampling_params=agreed_sampling_params)
                _record_discovery_warning(
                    target_warnings,
                    source=spec.catalog_source or "unknown",
                    model=model_id,
                    field="supported_sampling_params",
                    kind="conflicting_capability_metadata",
                    reason=(
                        f"{existing.catalog_source or 'existing'} and {spec.catalog_source or 'incoming'} "
                        "disagree; only parameters affirmed by both sources remain enabled"
                    ),
                )
                continue
            _record_discovery_rejection(
                target_rejections,
                source=spec.catalog_source or "unknown",
                model=model_id,
                kind="duplicate_model_id",
                reason=f"model id was already discovered from {existing.catalog_source or 'unknown'}",
            )
            continue
        target[model_id] = spec


def _replace_with_active_provider_partition(
    *,
    active: CatalogSnapshot,
    provider_prefix: str,
    facts: dict[str, CatalogFacts],
    provenance: dict[str, str],
    discovered: dict[str, ModelSpec],
    available_model_ids: set[str],
) -> None:
    """Retain one provider's complete last-known-good materialized partition."""
    prefix = f"{provider_prefix}/"
    for target in (facts, provenance, discovered):
        for model_id in [model_id for model_id in target if model_id.startswith(prefix)]:
            del target[model_id]
    available_model_ids.difference_update({model_id for model_id in available_model_ids if model_id.startswith(prefix)})
    facts.update({model_id: value for model_id, value in active.facts.items() if model_id.startswith(prefix)})
    provenance.update({model_id: value for model_id, value in active.provenance.items() if model_id.startswith(prefix)})
    discovered.update({model_id: value for model_id, value in active.discovered.items() if model_id.startswith(prefix)})
    available_model_ids.update(model_id for model_id in active.available_model_ids if model_id.startswith(prefix))


def _apply_direct_provider_inventory(
    *,
    provider: str,
    result: ProviderCatalogSourceResult,
    active: CatalogSnapshot | None,
    fetched_at: str,
    static_model_ids: set[str],
    facts: dict[str, CatalogFacts],
    provenance: dict[str, str],
    discovered: dict[str, ModelSpec],
    available_model_ids: set[str],
    warnings: list[dict[str, Any]],
) -> bool:
    """Apply one complete first-party inventory or retain its committed partition."""
    prefix = _DIRECT_INVENTORY_PREFIX[provider]
    if isinstance(result, ProviderCatalogSourceFailure):
        _record_discovery_warning(
            warnings,
            source=provider,
            model=f"{prefix}/*",
            field="inventory",
            kind="source_unavailable",
            reason=result.error,
        )
        if active is not None:
            _replace_with_active_provider_partition(
                active=active,
                provider_prefix=prefix,
                facts=facts,
                provenance=provenance,
                discovered=discovered,
                available_model_ids=available_model_ids,
            )
        return False

    canonical_models: dict[str, ProviderCatalogModel] = {}
    for model in result.models:
        canonical_id = get_canonical_model_id(model.canonical_id) or model.canonical_id
        if canonical_id in canonical_models:
            _record_discovery_warning(
                warnings,
                source=provider,
                model=canonical_id,
                field="id",
                kind="duplicate_canonical_model_id",
                reason="provider inventory returned multiple ids that resolve to the same AgentFlow canonical id",
            )
            if active is not None:
                _replace_with_active_provider_partition(
                    active=active,
                    provider_prefix=prefix,
                    facts=facts,
                    provenance=provenance,
                    discovered=discovered,
                    available_model_ids=available_model_ids,
                )
            return False
        canonical_models[canonical_id] = model

    incoming_discovered = {
        model_id: _provider_inventory_spec(model, fetched_at=fetched_at)
        for model_id, model in canonical_models.items()
        if model_id not in static_model_ids
    }
    incoming_available = set(canonical_models)
    if not _provider_partition_is_plausible(
        provider_prefix=prefix,
        available_model_ids=incoming_available,
        discovered=incoming_discovered,
        active=active,
        absolute_floor=1,
    ):
        if active is not None:
            _replace_with_active_provider_partition(
                active=active,
                provider_prefix=prefix,
                facts=facts,
                provenance=provenance,
                discovered=discovered,
                available_model_ids=available_model_ids,
            )
        return False

    provider_prefix = f"{prefix}/"
    available_model_ids.difference_update(
        {model_id for model_id in available_model_ids if model_id.startswith(provider_prefix)}
    )
    for model_id in [model_id for model_id in discovered if model_id.startswith(provider_prefix)]:
        del discovered[model_id]
    available_model_ids.update(incoming_available)
    discovered.update(incoming_discovered)
    for model_id in incoming_available & set(facts):
        provenance[model_id] = f"code_pricing+{provider}_inventory"
    return True


def _provider_partition_counts(
    *,
    provider_prefix: str,
    available_model_ids: set[str] | frozenset[str],
    discovered: dict[str, ModelSpec],
) -> tuple[int, int]:
    """Count materialized and AgentFlow-eligible models for one provider."""
    prefix = f"{provider_prefix}/"
    materialized = 0
    eligible = 0
    for model_id in available_model_ids:
        if not model_id.startswith(prefix):
            continue
        spec = discovered.get(model_id)
        if spec is None:
            try:
                spec = get_code_model_spec(model_id)
            except KeyError:
                continue
        materialized += 1
        if get_model_category(model_id) == "chat" and spec.supports_tools is not False:
            eligible += 1
    return materialized, eligible


def _provider_partition_is_plausible(
    *,
    provider_prefix: str,
    available_model_ids: set[str] | frozenset[str],
    discovered: dict[str, ModelSpec],
    active: CatalogSnapshot | None,
    absolute_floor: int,
) -> bool:
    """Validate the final provider partition before it can replace its LKG."""
    materialized, eligible = _provider_partition_counts(
        provider_prefix=provider_prefix,
        available_model_ids=available_model_ids,
        discovered=discovered,
    )
    active_materialized = 0
    active_eligible = 0
    if active is not None:
        active_materialized, active_eligible = _provider_partition_counts(
            provider_prefix=provider_prefix,
            available_model_ids=active.available_model_ids,
            discovered=active.discovered,
        )
    minimum_materialized = max(
        absolute_floor,
        math.ceil(active_materialized * _MIN_PROVIDER_PARTITION_RETENTION_RATIO),
    )
    minimum_eligible = max(
        absolute_floor,
        math.ceil(active_eligible * _MIN_PROVIDER_PARTITION_RETENTION_RATIO),
    )
    if materialized >= minimum_materialized and eligible >= minimum_eligible:
        return True

    data = {
        "source": provider_prefix,
        "materialized_count": materialized,
        "eligible_count": eligible,
        "active_materialized_count": active_materialized,
        "active_eligible_count": active_eligible,
        "minimum_materialized_count": minimum_materialized,
        "minimum_eligible_count": minimum_eligible,
    }
    logger.warning(
        f"{provider_prefix} catalog materialized an implausible partition; retaining its last-known-good partition",
        event="model_catalog.source_error",
        data=data,
    )
    safe_increment(
        "model_catalog.source_error",
        tags=[f"source:{provider_prefix}", "reason:implausible_materialized_partition"],
    )
    return False


# ---------------------------------------------------------------------------
# Source fetchers
# ---------------------------------------------------------------------------


async def _fetch_litellm_map(client: httpx.AsyncClient) -> tuple[dict[str, Any], str]:
    """Fetch the raw LiteLLM pricing map and a snapshot ref (sha/etag/timestamp)."""
    response = await client.get(_LITELLM_MAP_URL)
    response.raise_for_status()
    raw_map = response.json(parse_float=Decimal)
    if not isinstance(raw_map, dict):
        raise ModelCatalogRefreshError("LiteLLM model map did not parse to a JSON object")
    return raw_map, await _resolve_litellm_ref(client, response, raw_map=raw_map)


async def _resolve_litellm_ref(
    client: httpx.AsyncClient,
    map_response: httpx.Response,
    *,
    raw_map: dict[str, Any] | None = None,
) -> str:
    """Best-effort snapshot identifier: commit SHA, then ETag, then fetched-at time."""
    try:
        response = await client.get(
            _LITELLM_COMMITS_URL,
            params={"path": _LITELLM_MAP_PATH, "per_page": 1},
        )
        response.raise_for_status()
        commits = response.json()
        sha = commits[0]["sha"]
        if isinstance(sha, str) and sha:
            return sha[:12]
    except Exception as exc:  # noqa: BLE001 — ref lookup is best-effort; the map fetch already succeeded
        logger.info(
            f"LiteLLM commit SHA lookup failed; falling back to ETag: {exc}",
            event="model_catalog.ref_fallback",
        )
    etag = map_response.headers.get("etag", "").removeprefix("W/").strip('"').strip()
    return etag if etag else (_source_version(raw_map) if raw_map is not None else _utc_now_iso())


async def _fetch_xai_models(
    client: httpx.AsyncClient,
    *,
    api_key: str | None,
) -> list[dict[str, Any]] | None:
    """Fetch xAI first-party model facts; None when unconfigured or unavailable."""
    if not api_key:
        logger.info(
            "xAI catalog source skipped: installation platform key not configured",
            event="model_catalog.source_skipped",
            data={"source": "xai"},
        )
        return None
    try:
        response = await client.get(_XAI_MODELS_URL, headers={"Authorization": f"Bearer {api_key}"})
        response.raise_for_status()
        payload = response.json(parse_float=Decimal)
    except Exception as exc:  # noqa: BLE001 — secondary source; litellm facts still apply
        logger.warning(
            f"xAI catalog fetch failed; xai/* models keep their LiteLLM/code facts: {exc}",
            event="model_catalog.source_error",
            data={"source": "xai"},
        )
        safe_increment("model_catalog.source_error", tags=["source:xai"])
        return None
    models = payload.get("models") if isinstance(payload, dict) else None
    if not isinstance(models, list):
        logger.warning(
            "xAI catalog response missing 'models' list; skipping source",
            event="model_catalog.source_error",
            data={"source": "xai"},
        )
        safe_increment("model_catalog.source_error", tags=["source:xai"])
        return None
    valid_models = [model for model in models if isinstance(model, dict)]
    if len(valid_models) < _MIN_XAI_MODEL_ENTRIES:
        logger.warning(
            f"xAI catalog returned {len(valid_models)} valid models; retaining its last-known-good partition",
            event="model_catalog.source_error",
            data={
                "source": "xai",
                "valid_model_count": len(valid_models),
                "minimum_model_count": _MIN_XAI_MODEL_ENTRIES,
            },
        )
        safe_increment("model_catalog.source_error", tags=["source:xai", "reason:implausible_size"])
        return None
    return valid_models


async def _fetch_openrouter_models(
    client: httpx.AsyncClient,
    *,
    api_key: str | None,
) -> dict[str, dict[str, Any]] | None:
    """Fetch OpenRouter model facts keyed by OpenRouter model id; None when unavailable."""
    headers: dict[str, str] = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    try:
        response = await client.get(_OPENROUTER_MODELS_URL, headers=headers)
        response.raise_for_status()
        payload = response.json(parse_float=Decimal)
    except Exception as exc:  # noqa: BLE001 — optional source; code registry stays authoritative
        logger.warning(
            f"OpenRouter catalog fetch failed; openrouter/* models keep their code facts: {exc}",
            event="model_catalog.source_error",
            data={"source": "openrouter"},
        )
        safe_increment("model_catalog.source_error", tags=["source:openrouter"])
        return None
    models = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(models, list):
        logger.warning(
            "OpenRouter catalog response missing 'data' list; skipping source",
            event="model_catalog.source_error",
            data={"source": "openrouter"},
        )
        safe_increment("model_catalog.source_error", tags=["source:openrouter"])
        return None
    by_id: dict[str, dict[str, Any]] = {}
    for model in models:
        if not isinstance(model, dict):
            continue
        model_id = model.get("id")
        if isinstance(model_id, str) and model_id:
            by_id[model_id] = model
    if len(by_id) < _MIN_OPENROUTER_MODEL_ENTRIES:
        logger.warning(
            f"OpenRouter catalog returned {len(by_id)} valid models; retaining its last-known-good partition",
            event="model_catalog.source_error",
            data={
                "source": "openrouter",
                "valid_model_count": len(by_id),
                "minimum_model_count": _MIN_OPENROUTER_MODEL_ENTRIES,
            },
        )
        safe_increment("model_catalog.source_error", tags=["source:openrouter", "reason:implausible_size"])
        return None
    return by_id


async def _fetch_models_dev(client: httpx.AsyncClient) -> dict[str, Any] | None:
    """Fetch the models.dev catalog (cross-check only); None when unavailable."""
    try:
        response = await client.get(_MODELS_DEV_URL)
        response.raise_for_status()
        payload = response.json(parse_float=Decimal)
    except Exception as exc:  # noqa: BLE001 — warn-only source; refresh proceeds without the cross-check
        logger.warning(
            f"models.dev fetch failed; skipping pricing cross-check: {exc}",
            event="model_catalog.source_error",
            data={"source": "models_dev"},
        )
        safe_increment("model_catalog.source_error", tags=["source:models_dev"])
        return None
    return payload if isinstance(payload, dict) else None


def _fetch_direct_provider_inventories(
    *,
    openai_api_key: str | None,
    anthropic_api_key: str | None,
    gemini_api_key: str | None,
) -> dict[str, ProviderCatalogSourceResult]:
    """Read configured first-party model inventories off the event loop."""
    with httpx.Client(timeout=_FETCH_TIMEOUT_SECONDS, follow_redirects=False) as client:
        return refresh_http_provider_catalogs(
            cast(HttpClient, client),
            openai_api_key=openai_api_key,
            anthropic_api_key=anthropic_api_key,
            gemini_api_key=gemini_api_key,
        )


def _provider_inventory_release_date(model: ProviderCatalogModel, *, fetched_at: str) -> str:
    created_at = model.metadata.get("created_at")
    if isinstance(created_at, str):
        try:
            return datetime.fromisoformat(created_at.replace("Z", "+00:00")).date().isoformat()
        except ValueError:
            pass
    created = model.metadata.get("created")
    return _date_from_unix_timestamp(created) or _catalog_date(fetched_at)


def _provider_inventory_spec(model: ProviderCatalogModel, *, fetched_at: str) -> ModelSpec:
    default_temperature, min_temperature, max_temperature = _temperature_bounds_for_provider(model.provider)
    input_modalities = _as_string_set(model.capabilities.get("input_modalities"))
    return ModelSpec(
        name=model.display_name or _display_name_from_model_id(model.provider_model_id),
        context_window=model.limits.get("input_tokens"),
        provider=model.provider,
        description=model.description or f"First-party {model.provider} catalog model: {model.provider_model_id}",
        max_tokens=model.limits.get("output_tokens"),
        default_temperature=default_temperature,
        min_temperature=min_temperature,
        max_temperature=max_temperature,
        supports_vision="IMAGE" in input_modalities or "image" in input_modalities,
        supports_tools=None,
        supported_sampling_params=frozenset(),
        released_at=_provider_inventory_release_date(model, fetched_at=fetched_at),
        catalog_source=f"{model.provider}_inventory",
        catalog_discovered_at=fetched_at,
    )


# ---------------------------------------------------------------------------
# Normalization
# ---------------------------------------------------------------------------


class _LitellmTier(NamedTuple):
    """Lowest ``*_above_<N>k_tokens`` pricing tier carrying input and output rates."""

    threshold_tokens: int
    input: Decimal
    output: Decimal
    cached: Decimal | None
    cache_write: Decimal | None


def _find_litellm_entry(canonical_id: str, raw_map: dict[str, Any]) -> dict[str, Any] | None:
    candidates = model_cost_candidates(canonical_id)
    for alias in get_model_id_aliases(canonical_id):
        candidates.extend(model_cost_candidates(alias))
    for candidate in dict.fromkeys(candidates):
        found = raw_map.get(candidate)
        if isinstance(found, dict):
            return found
    return None


def _litellm_entry_is_active(entry: dict[str, Any], *, fetched_at: str) -> bool:
    raw_date = entry.get("deprecation_date")
    if raw_date is None:
        return True
    if not isinstance(raw_date, str) or not raw_date:
        return False
    try:
        return datetime.fromisoformat(raw_date).date() > datetime.fromisoformat(fetched_at).date()
    except ValueError:
        return False


def _litellm_available_model_ids(
    raw_map: dict[str, Any],
    canonical_ids: list[str],
    *,
    fetched_at: str,
) -> frozenset[str]:
    """Return code-owned direct models plus active LiteLLM-owned routes.

    Never add a raw LiteLLM ID here. A discovered ID becomes available only
    after ``_discover_litellm_models`` has built a complete ``ModelSpec`` for
    it, keeping persisted availability restart-safe. LiteLLM supplements
    direct-provider metadata; it cannot retire a code-owned model carrying a
    complete direct-provider rate card.
    """
    available: set[str] = set()
    for canonical_id in canonical_ids:
        code_spec = get_code_model_spec(canonical_id)
        if code_spec.provider in _LITELLM_METADATA_ONLY_PROVIDERS and _rate_table_is_valid(
            code_spec.cost_per_1k_tokens
        ):
            available.add(canonical_id)
            continue
        entry = _find_litellm_entry(canonical_id, raw_map)
        if entry is not None and _litellm_entry_is_active(entry, fetched_at=fetched_at):
            available.add(canonical_id)
    return frozenset(available)


def _parse_litellm_tier(entry: dict[str, Any]) -> _LitellmTier | None:
    """Parse ``*_above_<N>k_tokens`` keys into the lowest complete pricing tier."""
    tiers: dict[int, dict[str, Any]] = {}
    for key, value in entry.items():
        match = _TIER_KEY_RE.match(key)
        if match is None:
            continue
        tiers.setdefault(int(match.group(2)) * 1000, {})[match.group(1)] = value
    for threshold in sorted(tiers):
        rates = tiers[threshold]
        tier_input = _per_1k(rates.get("input_cost_per_token"))
        tier_output = _per_1k(rates.get("output_cost_per_token"))
        if tier_input is None or tier_output is None:
            continue
        return _LitellmTier(
            threshold_tokens=threshold,
            input=tier_input,
            output=tier_output,
            cached=_per_1k(rates.get("cache_read_input_token_cost")),
            cache_write=_per_1k(rates.get("cache_creation_input_token_cost")),
        )
    return None


def _litellm_service_tier_rates(
    entry: dict[str, Any],
    *,
    provider: str,
    base_rates: RateTable,
    key_suffix: str,
) -> RateTable | None:
    """Parse one non-context service-tier rate table from LiteLLM map keys."""
    input_rate = _per_1k(entry.get(f"input_cost_per_token_{key_suffix}"))
    output_rate = _per_1k(entry.get(f"output_cost_per_token_{key_suffix}"))
    if input_rate is None or output_rate is None:
        return None

    cached_rate = _per_1k(entry.get(f"cache_read_input_token_cost_{key_suffix}"))
    if cached_rate is None:
        cached_rate = base_rates.get("cached")
    cache_write_rate = _per_1k(entry.get(f"cache_creation_input_token_cost_{key_suffix}"))
    if cache_write_rate is None:
        cache_write_rate = base_rates.get("cache_write")
    return _rate_table(
        provider=provider,
        input_rate=input_rate,
        output_rate=output_rate,
        cached=cached_rate,
        cache_write=cache_write_rate,
    )


def _parse_litellm_service_tier(
    entry: dict[str, Any],
    *,
    key_suffix: str,
) -> _LitellmTier | None:
    """Parse ``*_above_<N>k_tokens_<tier>`` keys for one service tier."""
    tiers: dict[int, dict[str, Any]] = {}
    marker = f"k_tokens_{key_suffix}"
    for key, value in entry.items():
        if not key.endswith(marker):
            continue
        for rate_key in (
            "input_cost_per_token",
            "output_cost_per_token",
            "cache_read_input_token_cost",
            "cache_creation_input_token_cost",
        ):
            prefix = f"{rate_key}_above_"
            if not key.startswith(prefix):
                continue
            threshold_text = key.removeprefix(prefix).removesuffix(marker)
            if not threshold_text.isdigit():
                continue
            tiers.setdefault(int(threshold_text) * 1000, {})[rate_key] = value
    for threshold in sorted(tiers):
        rates = tiers[threshold]
        tier_input = _per_1k(rates.get("input_cost_per_token"))
        tier_output = _per_1k(rates.get("output_cost_per_token"))
        if tier_input is None or tier_output is None:
            continue
        return _LitellmTier(
            threshold_tokens=threshold,
            input=tier_input,
            output=tier_output,
            cached=_per_1k(rates.get("cache_read_input_token_cost")),
            cache_write=_per_1k(rates.get("cache_creation_input_token_cost")),
        )
    return None


def _litellm_service_tier_tables(
    entry: dict[str, Any],
    *,
    provider: str,
    base_rates: RateTable,
    long_context_rates: RateTable | None,
) -> tuple[ServiceTierRateTables | None, ServiceTierRateTables | None]:
    """Parse published service-tier pricing tables from LiteLLM metadata."""
    service_rates: ServiceTierRateTables = {}
    long_service_rates: ServiceTierRateTables = {}
    for service_tier, key_suffix in _SERVICE_TIER_KEY_SUFFIXES.items():
        rates = _litellm_service_tier_rates(
            entry,
            provider=provider,
            base_rates=base_rates,
            key_suffix=key_suffix,
        )
        if rates is not None:
            service_rates[service_tier] = rates

        long_tier = _parse_litellm_service_tier(entry, key_suffix=key_suffix)
        if long_tier is None:
            continue
        tier_cached = long_tier.cached
        if tier_cached is None:
            tier_cached = (
                long_context_rates.get("cached") if long_context_rates is not None else base_rates.get("cached")
            )
        tier_cache_write = long_tier.cache_write
        if tier_cache_write is None:
            tier_cache_write = (
                long_context_rates.get("cache_write")
                if long_context_rates is not None
                else base_rates.get("cache_write")
            )
        long_service_rates[service_tier] = _rate_table(
            provider=provider,
            input_rate=long_tier.input,
            output_rate=long_tier.output,
            cached=tier_cached,
            cache_write=tier_cache_write,
        )
    return service_rates or None, long_service_rates or None


def _litellm_facts(canonical_id: str, code_spec: ModelSpec, raw_map: dict[str, Any]) -> CatalogFacts | None:
    """Normalize one model's LiteLLM entry into overlay facts.

    Direct OpenAI, Anthropic, Bedrock, and Google prices remain code-owned,
    reviewed rate-card data. xAI also keeps reviewed code rates unless its
    first-party API supplies a live replacement. LiteLLM contributes only
    mutable routing metadata for these providers.
    """
    if canonical_id.startswith(f"{OPENROUTER_PROVIDER_ID}/"):
        return None

    entry = _find_litellm_entry(canonical_id, raw_map)
    if entry is None:
        return None

    if code_spec.provider in _LITELLM_METADATA_ONLY_PROVIDERS:
        code_rates = code_spec.cost_per_1k_tokens
        if code_rates is None:
            return None
        return CatalogFacts(
            cost_per_1k_tokens=dict(code_rates),
            long_context_token_threshold=code_spec.long_context_token_threshold,
            long_context_cost_per_1k_tokens=(
                dict(code_spec.long_context_cost_per_1k_tokens)
                if code_spec.long_context_cost_per_1k_tokens is not None
                else None
            ),
            service_tier_cost_per_1k_tokens=(
                {tier: dict(rates) for tier, rates in code_spec.service_tier_cost_per_1k_tokens.items()}
                if code_spec.service_tier_cost_per_1k_tokens is not None
                else None
            ),
            long_context_service_tier_cost_per_1k_tokens=(
                {tier: dict(rates) for tier, rates in code_spec.long_context_service_tier_cost_per_1k_tokens.items()}
                if code_spec.long_context_service_tier_cost_per_1k_tokens is not None
                else None
            ),
            context_window=_positive_int(entry.get("max_input_tokens")),
            max_tokens=_positive_int(entry.get("max_output_tokens")),
        )

    input_rate = _per_1k(entry.get("input_cost_per_token"))
    output_rate = _per_1k(entry.get("output_cost_per_token"))
    if input_rate is None or output_rate is None:
        return None

    code_rates = code_spec.cost_per_1k_tokens
    if code_rates is None:
        return None

    cached_rate = _per_1k(entry.get("cache_read_input_token_cost"))
    if cached_rate is None:
        cached_rate = code_rates.get("cached")
    cache_write_rate = _per_1k(entry.get("cache_creation_input_token_cost"))
    if cache_write_rate is None:
        cache_write_rate = code_rates.get("cache_write")
    base_rates = _rate_table(
        provider=code_spec.provider,
        input_rate=input_rate,
        output_rate=output_rate,
        cached=cached_rate,
        cache_write=cache_write_rate,
    )

    threshold: int | None = None
    tier_rates: RateTable | None = None
    tier = _parse_litellm_tier(entry)
    if tier is not None:
        threshold = tier.threshold_tokens
        code_tier = code_spec.long_context_cost_per_1k_tokens
        tier_cached = tier.cached
        if tier_cached is None:
            tier_cached = code_tier["cached"] if code_tier is not None else cached_rate
        tier_cache_write = tier.cache_write
        if tier_cache_write is None:
            tier_cache_write = code_tier.get("cache_write") if code_tier is not None else code_rates.get("cache_write")
        tier_rates = _rate_table(
            provider=code_spec.provider,
            input_rate=tier.input,
            output_rate=tier.output,
            cached=tier_cached,
            cache_write=tier_cache_write,
        )
    service_tier_rates, long_context_service_tier_rates = _litellm_service_tier_tables(
        entry,
        provider=code_spec.provider,
        base_rates=base_rates,
        long_context_rates=tier_rates,
    )

    return CatalogFacts(
        cost_per_1k_tokens=base_rates,
        long_context_token_threshold=threshold,
        long_context_cost_per_1k_tokens=tier_rates,
        service_tier_cost_per_1k_tokens=service_tier_rates,
        long_context_service_tier_cost_per_1k_tokens=long_context_service_tier_rates,
        context_window=_positive_int(entry.get("max_input_tokens")),
        max_tokens=_positive_int(entry.get("max_output_tokens")),
    )


def _openrouter_facts(
    canonical_id: str,
    code_spec: ModelSpec,
    openrouter_models: dict[str, dict[str, Any]],
) -> CatalogFacts | None:
    if not canonical_id.startswith("openrouter/"):
        return None
    openrouter_model_id = canonical_id.split("/", 1)[1]
    entry = openrouter_models.get(openrouter_model_id)
    if entry is None:
        return None
    pricing = entry.get("pricing")
    if not isinstance(pricing, dict):
        return None
    input_rate = _decimal_per_1k(pricing.get("prompt"))
    output_rate = _decimal_per_1k(pricing.get("completion"))
    if input_rate is None or output_rate is None:
        return None
    cached_rate = _decimal_per_1k(pricing.get("input_cache_read"))
    cache_write_rate = _decimal_per_1k(pricing.get("input_cache_write"))
    top_provider = entry.get("top_provider")
    if not isinstance(top_provider, dict):
        top_provider = {}
    context_window = _positive_int(entry.get("context_length")) or _positive_int(top_provider.get("context_length"))
    max_tokens = _positive_int(top_provider.get("max_completion_tokens"))
    if max_tokens is None:
        max_tokens = code_spec.max_tokens
    reasoning = _openrouter_reasoning_capabilities(entry) if "reasoning" in entry else None
    return CatalogFacts(
        cost_per_1k_tokens=_rate_table(
            provider=code_spec.provider,
            input_rate=input_rate,
            output_rate=output_rate,
            cached=cached_rate,
            cache_write=cache_write_rate,
        ),
        long_context_token_threshold=None,
        long_context_cost_per_1k_tokens=None,
        service_tier_cost_per_1k_tokens=None,
        long_context_service_tier_cost_per_1k_tokens=None,
        context_window=context_window,
        max_tokens=max_tokens,
        reasoning=reasoning,
    )


def _find_xai_entry(canonical_id: str, xai_models: list[dict[str, Any]]) -> dict[str, Any] | None:
    bare_id = canonical_id.split("/", 1)[1]
    for model in xai_models:
        aliases = model.get("aliases")
        if model.get("id") == bare_id or (isinstance(aliases, list) and bare_id in aliases):
            return model
    return None


def _merge_xai_facts(
    code_spec: ModelSpec,
    facts: CatalogFacts | None,
    entry: dict[str, Any],
) -> CatalogFacts | None:
    """Overlay xAI first-party values field-by-field onto LiteLLM-derived facts.

    When LiteLLM didn't cover the model, xAI alone can supply the facts as long
    as it provides both base input and output rates. xAI publishes cached-read
    pricing but no separate cache-creation bucket, which ``_rate_table``
    enforces for every table here.

    Returns ``facts`` itself (same object) when the entry carries nothing
    usable — the caller distinguishes "xai applied" by object identity.
    """
    input_rate = _xai_per_1k(entry.get("prompt_text_token_price"))
    output_rate = _xai_per_1k(entry.get("completion_text_token_price"))
    cached_rate = _xai_per_1k(entry.get("cached_prompt_text_token_price"))
    if input_rate is None and output_rate is None and cached_rate is None:
        return facts

    if facts is None:
        if input_rate is None or output_rate is None:
            return facts
        if cached_rate is None:
            code_rates = code_spec.cost_per_1k_tokens
            if code_rates is None:
                return facts
            cached_rate = code_rates["cached"]
        merged = CatalogFacts(
            cost_per_1k_tokens=_rate_table(
                provider=code_spec.provider,
                input_rate=input_rate,
                output_rate=output_rate,
                cached=cached_rate,
                cache_write=None,
            ),
            long_context_token_threshold=None,
            long_context_cost_per_1k_tokens=None,
            service_tier_cost_per_1k_tokens=None,
            long_context_service_tier_cost_per_1k_tokens=None,
            context_window=None,
            max_tokens=None,
        )
    else:
        rates = dict(facts.cost_per_1k_tokens)
        if input_rate is not None:
            rates["input"] = input_rate
        if output_rate is not None:
            rates["output"] = output_rate
        if cached_rate is not None:
            rates["cached"] = cached_rate
        merged = replace(facts, cost_per_1k_tokens=rates)

    threshold = _positive_int(entry.get("long_context_threshold"))
    tier_input = _xai_per_1k(entry.get("prompt_text_token_price_long_context"))
    tier_output = _xai_per_1k(entry.get("completion_text_token_price_long_context"))
    if threshold is not None and tier_input is not None and tier_output is not None:
        merged = replace(
            merged,
            long_context_token_threshold=threshold,
            long_context_cost_per_1k_tokens=_rate_table(
                provider=code_spec.provider,
                input_rate=tier_input,
                output_rate=tier_output,
                cached=merged.cost_per_1k_tokens["cached"],
                cache_write=None,
            ),
        )
    return merged


def _models_dev_rates(canonical_id: str, code_spec: ModelSpec, models_dev: dict[str, Any]) -> RateTable:
    """Per-1k input/output reference rates from models.dev; empty when absent."""
    litellm_prefix, bare_id = canonical_id.split("/", 1)
    for provider_key in dict.fromkeys((litellm_prefix, code_spec.provider)):
        provider_entry = models_dev.get(provider_key)
        if not isinstance(provider_entry, dict):
            continue
        models = provider_entry.get("models")
        if not isinstance(models, dict):
            continue
        model_entry = models.get(bare_id)
        if not isinstance(model_entry, dict):
            continue
        cost = model_entry.get("cost")
        if not isinstance(cost, dict):
            continue
        rates: RateTable = {}
        for key in ("input", "output"):
            value = cost.get(key)
            if isinstance(value, (Decimal, int, float, str)) and not isinstance(value, bool):
                try:
                    rate = value if isinstance(value, Decimal) else Decimal(str(value))
                except (ValueError, ArithmeticError):
                    continue
                if rate.is_finite() and rate >= 0:
                    rates[key] = rate / Decimal(_MODELS_DEV_PRICE_DIVISOR)
        return rates
    return {}


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def _finding(model: str, field: str, kind: str, code_value: Any, applied_value: Any) -> dict[str, Any]:
    def rendered(value: Any) -> Any:
        return canonical_rate_string(value) if isinstance(value, Decimal) else value

    return {
        "model": model,
        "field": field,
        "kind": kind,
        "code_value": rendered(code_value),
        "applied_value": rendered(applied_value),
    }


def _rate_change_out_of_bounds(current: Decimal | None, new: Decimal) -> bool:
    """True when a rate moves more than the allowed factor vs the current rate.

    A currently-zero rate jumping to any positive value is an unbounded
    increase (the over-billing direction), so it is out of bounds too. A new
    rate of zero is handled by the dedicated zero-rate check.
    """
    if current is None or new == 0:
        return False
    if current == 0:
        return new > 0
    return max(new / current, current / new) > Decimal(str(_MAX_RATE_CHANGE_FACTOR))


def _retain_published_cache_rates(
    canonical_id: str,
    code_spec: ModelSpec,
    facts: CatalogFacts,
) -> tuple[CatalogFacts, list[dict[str, Any]]]:
    """Restore code-pinned cache rates a refresh stopped publishing.

    A dynamic source that drops ``input_cache_read`` / ``input_cache_write`` for
    a curated route would null a rate the code registry pins, and the next
    cache-using turn on that route would then be billed off an estimate rather
    than the rate we published. The refresh keeps every other fact it carries;
    only the dropped bucket reverts to the code rate, and each reversion emits a
    non-blocking finding.

    Buckets the code registry itself leaves unpublished stay unpublished, so a
    later refresh can still clear a stale dynamic overlay.
    """
    findings: list[dict[str, Any]] = []

    def _retained(
        table_name: str,
        new_table: dict[str, float | None],
        code_table: dict[str, float | None],
    ) -> dict[str, float | None]:
        retained = new_table
        for bucket in _RETAINED_CACHE_RATE_BUCKETS:
            code_rate = code_table.get(bucket)
            # A zero code rate is skipped deliberately: restoring it would trip
            # the zero_rate rejection and discard the whole refresh.
            if not code_rate or retained.get(bucket) is not None:
                continue
            retained = {**retained, bucket: code_rate}
            findings.append(
                _finding(canonical_id, f"{table_name}.{bucket}", "retained_published_rate", code_rate, code_rate)
            )
        return retained

    def _retained_tiers(
        table_name: str,
        new_tables: dict[str, dict[str, float | None]] | None,
        code_tables: dict[str, dict[str, float | None]],
        code_default: dict[str, float | None],
    ) -> dict[str, dict[str, float | None]] | None:
        if new_tables is None:
            return None
        return {
            service_tier: _retained(f"{table_name}.{service_tier}", rates, code_tables.get(service_tier, code_default))
            for service_tier, rates in new_tables.items()
        }

    code_rates = code_spec.cost_per_1k_tokens or {}
    code_tier_rates = code_spec.long_context_cost_per_1k_tokens
    new_tier_rates = facts.long_context_cost_per_1k_tokens
    retained_facts = replace(
        facts,
        cost_per_1k_tokens=_retained("cost_per_1k_tokens", facts.cost_per_1k_tokens, code_rates),
        long_context_cost_per_1k_tokens=(
            None
            if new_tier_rates is None
            else _retained("long_context_cost_per_1k_tokens", new_tier_rates, code_tier_rates or code_rates)
        ),
        service_tier_cost_per_1k_tokens=_retained_tiers(
            "service_tier_cost_per_1k_tokens",
            facts.service_tier_cost_per_1k_tokens,
            code_spec.service_tier_cost_per_1k_tokens or {},
            code_rates,
        ),
        long_context_service_tier_cost_per_1k_tokens=_retained_tiers(
            "long_context_service_tier_cost_per_1k_tokens",
            facts.long_context_service_tier_cost_per_1k_tokens,
            code_spec.long_context_service_tier_cost_per_1k_tokens or {},
            code_tier_rates or code_rates,
        ),
    )
    return retained_facts, findings


def _validate_model_facts(
    canonical_id: str,
    effective_spec: ModelSpec,
    facts: CatalogFacts,
) -> dict[str, Any] | None:
    """Return a rejection finding for out-of-bounds facts, or None when valid.

    Bounds and zero-rate checks use the currently effective rates so bad facts
    cannot ratchet in. Runs after :func:`_retain_published_cache_rates`, which
    already restored any pinned cache rate the refresh dropped.
    """
    new_tier_rates = facts.long_context_cost_per_1k_tokens
    rate_tables: list[tuple[str, RateTable]] = [("cost_per_1k_tokens", facts.cost_per_1k_tokens)]
    if new_tier_rates is not None:
        rate_tables.append(("long_context_cost_per_1k_tokens", new_tier_rates))
    for service_tier, rates in (facts.service_tier_cost_per_1k_tokens or {}).items():
        rate_tables.append((f"service_tier_cost_per_1k_tokens.{service_tier}", rates))
    for service_tier, rates in (facts.long_context_service_tier_cost_per_1k_tokens or {}).items():
        rate_tables.append((f"long_context_service_tier_cost_per_1k_tokens.{service_tier}", rates))
    for table_name, table in rate_tables:
        for key, value in table.items():
            if value is None:
                continue
            if not _exact_rate_is_valid(value):
                return _finding(canonical_id, f"{table_name}.{key}", "non_finite_rate", None, value)
            if value < 0:
                return _finding(canonical_id, f"{table_name}.{key}", "negative_rate", None, value)

    def _invalid_rate_transition(
        table_name: str,
        new_table: RateTable,
        current_table: RateTable,
    ) -> dict[str, Any] | None:
        for key, value in new_table.items():
            current = current_table.get(key)
            if value == 0 and current is not None and current > 0:
                return _finding(canonical_id, f"{table_name}.{key}", "zero_rate", current, 0)
        return None

    new_rates = facts.cost_per_1k_tokens
    effective_rates = effective_spec.cost_per_1k_tokens or {}
    if finding := _invalid_rate_transition("cost_per_1k_tokens", new_rates, effective_rates):
        return finding

    for key in ("input", "output"):
        current = effective_rates.get(key)
        if _rate_change_out_of_bounds(current, new_rates[key]):
            return _finding(
                canonical_id, f"cost_per_1k_tokens.{key}", "rate_change_exceeds_bounds", current, new_rates[key]
            )

    effective_service_rates = effective_spec.service_tier_cost_per_1k_tokens or {}
    for service_tier, rates in (facts.service_tier_cost_per_1k_tokens or {}).items():
        current_rates = effective_service_rates.get(service_tier, effective_rates)
        if finding := _invalid_rate_transition(f"service_tier_cost_per_1k_tokens.{service_tier}", rates, current_rates):
            return finding
        for key in ("input", "output"):
            current = current_rates.get(key)
            if _rate_change_out_of_bounds(current, rates[key]):
                return _finding(
                    canonical_id,
                    f"service_tier_cost_per_1k_tokens.{service_tier}.{key}",
                    "rate_change_exceeds_bounds",
                    current,
                    rates[key],
                )

    effective_tier_rates = effective_spec.long_context_cost_per_1k_tokens
    if new_tier_rates is not None and effective_tier_rates is not None:
        if finding := _invalid_rate_transition("long_context_cost_per_1k_tokens", new_tier_rates, effective_tier_rates):
            return finding
        for key in ("input", "output"):
            current = effective_tier_rates.get(key)
            if _rate_change_out_of_bounds(current, new_tier_rates[key]):
                return _finding(
                    canonical_id,
                    f"long_context_cost_per_1k_tokens.{key}",
                    "rate_change_exceeds_bounds",
                    current,
                    new_tier_rates[key],
                )
    effective_long_service_rates = effective_spec.long_context_service_tier_cost_per_1k_tokens or {}
    for service_tier, rates in (facts.long_context_service_tier_cost_per_1k_tokens or {}).items():
        current_rates = effective_long_service_rates.get(service_tier, effective_tier_rates or effective_rates)
        if finding := _invalid_rate_transition(
            f"long_context_service_tier_cost_per_1k_tokens.{service_tier}",
            rates,
            current_rates,
        ):
            return finding
        for key in ("input", "output"):
            current = current_rates.get(key)
            if _rate_change_out_of_bounds(current, rates[key]):
                return _finding(
                    canonical_id,
                    f"long_context_service_tier_cost_per_1k_tokens.{service_tier}.{key}",
                    "rate_change_exceeds_bounds",
                    current,
                    rates[key],
                )
    return None


def _collect_model_warnings(
    canonical_id: str,
    facts: CatalogFacts,
    reference_rates: RateTable,
) -> list[dict[str, Any]]:
    """Non-blocking applied findings for source disagreements.

    Accepted LiteLLM limit reductions are intentionally quiet: the dynamic catalog
    owns mutable token limits, so lower applied limits should not re-emit
    recurring ``limit_shrunk`` warning logs or metrics after provider updates.
    """
    warnings: list[dict[str, Any]] = []

    applied_rates = facts.cost_per_1k_tokens
    for key in ("input", "output"):
        reference = reference_rates.get(key)
        applied = applied_rates[key]
        if not reference or not applied:
            continue
        if abs(applied - reference) / reference > Decimal(str(_CROSS_CHECK_DISAGREEMENT_RATIO)):
            warnings.append(
                _finding(canonical_id, f"cost_per_1k_tokens.{key}", "models_dev_disagreement", reference, applied)
            )
    return warnings


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class ModelCatalogService:
    """Holds the active/previous catalog snapshots and applies the overlay."""

    def __init__(self) -> None:
        self._active: CatalogSnapshot | None = None
        self._previous: CatalogSnapshot | None = None
        self._refresh_lock = asyncio.Lock()
        self._persisted_snapshot_loaded = False
        self._persisted_snapshot_path: str | None = None
        self._persisted_snapshot_last_error: str | None = None
        self._catalog_degraded_reason: str | None = None
        self._local_snapshot_mirror_path: str | None = None
        self._local_snapshot_mirror_last_error: str | None = None
        self._litellm_projection_status: dict[str, Any] | None = None
        self._litellm_projection_error: str | None = None
        self._priced_bedrock_model_ids: frozenset[str] = frozenset()
        self._database_revision = 0
        self._last_refresh_error: str | None = None
        self._last_refresh_succeeded_at: str | None = None
        self._platform_secrets_manager = SecretsManagerService()

    @property
    def active_snapshot_id(self) -> str | None:
        return self._active.snapshot_id if self._active is not None else None

    def has_catalog_rate_card_pricing(self, model_id: str) -> bool:
        """Return whether the active snapshot carries exact multidimensional pricing."""
        if self._active is None or not model_id.startswith("bedrock/"):
            return False
        from framework.billing.bedrock_billing_dimensions import bedrock_pricing_model_id

        try:
            priced_model = bedrock_pricing_model_id(model_id)
        except ValueError:
            return False
        return priced_model in self._priced_bedrock_model_ids

    def _install_persisted_snapshot(
        self,
        snapshot: CatalogSnapshot,
        *,
        source: str,
        ready: bool = True,
        degraded_reason: str | None = None,
        overrides: dict[str, ModelSpec] | None = None,
    ) -> bool:
        if self.active_snapshot_id == snapshot.snapshot_id:
            self._persisted_snapshot_loaded = True
            self._persisted_snapshot_path = source
            self._persisted_snapshot_last_error = None
            self._catalog_degraded_reason = degraded_reason
            set_model_catalog_ready(ready)
            return True
        try:
            self._apply(snapshot, overrides=overrides)
        except (KeyError, ValueError) as exc:
            self._persisted_snapshot_loaded = False
            self._persisted_snapshot_path = source
            self._persisted_snapshot_last_error = str(exc)
            safe_increment("model_catalog.snapshot_load", tags=["outcome:failed"])
            logger.warning(
                f"Persisted model catalog snapshot failed registry validation; "
                f"serving static candidates until refresh: {exc}",
                event="model_catalog.snapshot_load_failed",
                data={"path": source, "snapshot_id": snapshot.snapshot_id},
            )
            return False
        # Both database heads and local mirrors contain snapshots that passed
        # the same publication validation before they were written.
        set_model_catalog_ready(ready)
        self._previous = self._active
        self._active = snapshot
        self._persisted_snapshot_loaded = True
        self._persisted_snapshot_path = source
        self._persisted_snapshot_last_error = None
        self._catalog_degraded_reason = degraded_reason
        safe_increment("model_catalog.snapshot_load", tags=["outcome:success"])
        logger.info(
            f"Loaded persisted model catalog snapshot {snapshot.snapshot_id} "
            f"({len(snapshot.facts)} models covered, {len(snapshot.discovered)} discovered)",
            event="model_catalog.snapshot_loaded",
            data={
                "snapshot_id": snapshot.snapshot_id,
                "path": source,
                "covered": len(snapshot.facts),
                "discovered": len(snapshot.discovered),
            },
        )
        return True

    def load_persisted_snapshot(self) -> bool:
        """Synchronously install the last good persisted snapshot, if present.

        Called during FastAPI lifespan before the app yields and starts serving
        traffic, so model policy/admin endpoints see the latest known catalog
        immediately after a process restart. Invalid/corrupt snapshots are
        rejected as a whole; the static code-owned candidates remain available
        while the refresh loop attempts to apply a valid dynamic snapshot.
        """
        if self._active is None:
            set_model_catalog_ready(False)
        path = _model_catalog_snapshot_path()
        try:
            snapshot = _read_persisted_catalog_snapshot()
        except ModelCatalogSnapshotLoadError as exc:
            self._persisted_snapshot_loaded = False
            self._persisted_snapshot_path = str(path)
            self._persisted_snapshot_last_error = str(exc)
            safe_increment("model_catalog.snapshot_load", tags=["outcome:failed"])
            logger.warning(
                f"Persisted model catalog snapshot could not be loaded; serving static candidates until refresh: {exc}",
                event="model_catalog.snapshot_load_failed",
                data={"path": str(path)},
            )
            return False
        if snapshot is None:
            self._persisted_snapshot_loaded = False
            self._persisted_snapshot_path = str(path)
            self._persisted_snapshot_last_error = None
            safe_increment("model_catalog.snapshot_load", tags=["outcome:miss"])
            return False
        return self._install_persisted_snapshot(
            snapshot,
            source=str(path),
            degraded_reason="Serving a validated local last-known-good snapshot until the next successful live refresh",
        )

    async def load_persisted_snapshot_from_database(self) -> bool:
        """Converge to the shared snapshot, with validated local LKG fallback."""
        async with self._refresh_lock:
            return await self._load_persisted_snapshot_from_database_locked()

    def _serve_validated_lkg_after_database_issue(self, database_issue: str) -> bool:
        """Keep a validated active/local snapshot while retaining DB diagnostics."""
        if self._active is not None:
            self._catalog_degraded_reason = (
                "Continuing to serve the active validated snapshot because the configured global catalog "
                f"database cannot supply an installable head: {database_issue}"
            )
            self._persisted_snapshot_last_error = database_issue
            set_model_catalog_ready(True)
            return True
        if self.load_persisted_snapshot():
            self._catalog_degraded_reason = (
                "Serving a validated local last-known-good snapshot because the configured global catalog "
                f"database cannot supply an installable head: {database_issue}"
            )
            self._persisted_snapshot_last_error = database_issue
            return True
        local_issue = self._persisted_snapshot_last_error
        self._persisted_snapshot_loaded = False
        self._persisted_snapshot_path = "database:model_catalog_snapshots"
        self._persisted_snapshot_last_error = (
            f"{database_issue}; no validated local last-known-good snapshot is usable"
            + (f": {local_issue}" if local_issue else "")
        )
        return False

    async def _load_persisted_snapshot_from_database_locked(self) -> bool:
        from framework.llm.model_catalog_store import (
            ModelCatalogStoreError,
            database_catalog_persistence_configured,
            load_model_catalog_head,
            load_model_catalog_state,
        )

        try:
            if (
                self._active is not None
                and self._database_revision > 0
                and self._persisted_snapshot_path == "database:model_catalog_snapshots"
            ):
                head = await load_model_catalog_head()
                if (
                    head is not None
                    and self.active_snapshot_id == head.snapshot_id
                    and self._database_revision == head.revision
                ):
                    self._persisted_snapshot_loaded = True
                    self._persisted_snapshot_last_error = None
                    self._catalog_degraded_reason = None
                    self._last_refresh_succeeded_at = head.committed_at.isoformat()
                    set_model_catalog_ready(True)
                    return True
            state = await load_model_catalog_state()
        except ModelCatalogStoreError as exc:
            database_error = str(exc)
            if self._serve_validated_lkg_after_database_issue(database_error):
                return True
            raise ModelCatalogRefreshError(self._persisted_snapshot_last_error or database_error) from exc
        if state is not None:
            # Preserve the observed monotonic head even when this rolling
            # application version cannot install its payload.
            self._database_revision = state.revision
        payload = state.payload if state is not None else None
        if payload is not None:
            try:
                snapshot = _catalog_snapshot_from_payload(payload)
            except ModelCatalogSnapshotLoadError as exc:
                database_issue = str(exc)
                logger.warning(
                    f"Global model catalog snapshot is invalid; attempting validated local fallback: {exc}",
                    event="model_catalog.database_snapshot_invalid",
                )
            else:
                try:
                    overrides = self._validate_snapshot_for_publication(snapshot)
                except (KeyError, ValueError) as exc:
                    database_issue = str(exc)
                    logger.warning(
                        "Global model catalog snapshot failed publication validation; "
                        f"attempting validated local fallback: {exc}",
                        event="model_catalog.database_snapshot_incompatible",
                        data={"revision": self._database_revision, "reason": database_issue},
                    )
                else:
                    installed = self._install_persisted_snapshot(
                        snapshot,
                        source="database:model_catalog_snapshots",
                        ready=True,
                        overrides=overrides,
                    )
                    if installed and state is not None:
                        self._last_refresh_succeeded_at = state.committed_at.isoformat()
                        self._mirror_snapshot_locally(snapshot)
                        return True
                    database_issue = self._persisted_snapshot_last_error or (
                        "Global model catalog head is incompatible with this registry version"
                    )
                    logger.warning(
                        "Global model catalog snapshot could not be installed; attempting validated local fallback",
                        event="model_catalog.database_snapshot_incompatible",
                        data={"revision": self._database_revision, "reason": database_issue},
                    )
            if self._serve_validated_lkg_after_database_issue(database_issue):
                return True
            raise ModelCatalogRefreshError(self._persisted_snapshot_last_error or database_issue)
        if database_catalog_persistence_configured():
            safe_increment("model_catalog.snapshot_load", tags=["outcome:miss"])
            database_issue = "Configured global model catalog database has no committed head"
            if self._serve_validated_lkg_after_database_issue(database_issue):
                return True
            raise ModelCatalogRefreshError(self._persisted_snapshot_last_error or database_issue)
        return self.load_persisted_snapshot()

    async def refresh(self) -> CatalogSnapshot:
        """Fetch, validate, commit, then atomically publish a catalog snapshot."""
        if not config_settings.MODEL_CATALOG_AUTO_REFRESH:
            raise ModelCatalogDisabledError("Model catalog auto-refresh is disabled (MODEL_CATALOG_AUTO_REFRESH)")
        async with self._refresh_lock:
            from framework.llm.model_catalog_store import (
                commit_model_catalog_snapshot,
                database_catalog_persistence_configured,
                model_catalog_refresh_lease,
            )

            database_configured = database_catalog_persistence_configured()
            async with model_catalog_refresh_lease() as lease_acquired:
                if not lease_acquired:
                    await self._load_persisted_snapshot_from_database_locked()
                    if self._active is None:
                        raise ModelCatalogRefreshError("Another replica owns refresh and no committed snapshot exists")
                    return self._active
                return await self._refresh_locked(
                    database_configured=database_configured,
                    commit_snapshot=commit_model_catalog_snapshot,
                )

    async def _refresh_locked(self, *, database_configured: bool, commit_snapshot: Any) -> CatalogSnapshot:
        """Refresh while both the process lock and optional global lease are held."""
        try:
            snapshot = await self._build_snapshot()
        except ModelCatalogRefreshError as exc:
            self._record_refresh_failure(exc)
            raise
        try:
            overrides = self._validate_snapshot_for_publication(snapshot)
        except (KeyError, ValueError) as exc:
            failure = ModelCatalogRefreshError(f"Model catalog snapshot failed registry validation: {exc}")
            self._record_refresh_failure(failure)
            raise failure from exc

        if database_configured:
            try:
                provider_rate_cards = _provider_rate_cards_for_snapshot(snapshot, overrides=overrides)
            except (RuntimeError, TypeError, ValueError) as exc:
                failure = ModelCatalogRefreshError(f"Model catalog provider rate cards could not be built: {exc}")
                self._record_refresh_failure(failure)
                raise failure from exc
            result = await commit_snapshot(
                _catalog_snapshot_to_payload(snapshot),
                expected_revision=self._database_revision,
                provider_rate_cards=provider_rate_cards,
            )
            if result is None:
                failure = ModelCatalogRefreshError(
                    "Model catalog snapshot could not be durably committed in the configured global catalog database"
                )
                self._record_refresh_failure(failure)
                raise failure
            self._database_revision = result.state.revision
            self._persisted_snapshot_path = "database:model_catalog_snapshots"
            self._persisted_snapshot_last_error = None
            if not result.committed:
                try:
                    winner = _catalog_snapshot_from_payload(result.state.payload)
                    winner_overrides = self._validate_snapshot_for_publication(winner)
                except (KeyError, ValueError, ModelCatalogSnapshotLoadError) as exc:
                    failure = ModelCatalogRefreshError(f"Committed global catalog head is invalid: {exc}")
                    self._record_refresh_failure(failure)
                    raise failure from exc
                self._mirror_snapshot_locally(winner)
                self._activate_snapshot(winner, overrides=winner_overrides)
                self._last_refresh_error = None
                self._last_refresh_succeeded_at = result.state.committed_at.isoformat()
                return winner
            self._mirror_snapshot_locally(snapshot)
        elif not self._persist_snapshot(snapshot):
            failure = ModelCatalogRefreshError(
                f"Model catalog snapshot could not be durably persisted at {_model_catalog_snapshot_path()}"
            )
            self._record_refresh_failure(failure)
            raise failure

        try:
            overridden = self._activate_snapshot(snapshot, overrides=overrides)
        except (KeyError, ValueError) as exc:
            failure = ModelCatalogRefreshError(f"Model catalog snapshot failed registry validation: {exc}")
            self._record_refresh_failure(failure)
            raise failure from exc
        self._last_refresh_error = None
        self._last_refresh_succeeded_at = _utc_now_iso()
        non_blocking_findings = len(snapshot.warnings)
        safe_increment("model_catalog.refresh", tags=["outcome:success"])
        logger.info(
            f"Model catalog refreshed: snapshot {snapshot.snapshot_id} "
            f"({len(snapshot.facts)} models covered, {overridden} overridden, "
            f"{len(snapshot.discovered)} discovered, {len(snapshot.rejected)} rejected, "
            f"{non_blocking_findings} non-blocking findings)",
            event="model_catalog.refreshed",
            data={
                "snapshot_id": snapshot.snapshot_id,
                "covered": len(snapshot.facts),
                "overridden": overridden,
                "discovered": len(snapshot.discovered),
                "rejected": len(snapshot.rejected),
                "warnings": non_blocking_findings,
                "non_blocking_findings": non_blocking_findings,
            },
        )
        return snapshot

    def _record_refresh_failure(self, exc: Exception) -> None:
        self._last_refresh_error = str(exc)
        safe_increment("model_catalog.refresh", tags=["outcome:failed"])
        logger.warning(
            f"Model catalog refresh failed; continuing to serve committed snapshot {self.active_snapshot_id!r}: {exc}",
            event="model_catalog.refresh_failed",
            data={"active_snapshot_id": self.active_snapshot_id},
        )

    def _validate_snapshot_for_publication(self, snapshot: CatalogSnapshot) -> dict[str, ModelSpec]:
        materialized_ids = set(get_supported_model_ids()) | set(snapshot.discovered)
        unknown_available = sorted(set(snapshot.available_model_ids) - materialized_ids)
        if unknown_available:
            raise ValueError("Available model ids lack materialized specs: " + ", ".join(unknown_available))
        unavailable_discovered = sorted(set(snapshot.discovered) - set(snapshot.available_model_ids))
        if unavailable_discovered:
            raise ValueError("Discovered model specs must all be available: " + ", ".join(unavailable_discovered))
        overrides = self._overrides_for_snapshot(snapshot)
        validate_catalog_model_specs(
            overrides=overrides,
            discovered=snapshot.discovered,
            available_model_ids=snapshot.available_model_ids,
        )
        if config_settings.MODEL_CATALOG_LITELLM_PROJECTION_ENABLED:
            from framework.llm.model_cost_projection import build_model_cost_projection

            build_model_cost_projection(snapshot)
        return overrides

    def _activate_snapshot(self, snapshot: CatalogSnapshot, *, overrides: dict[str, ModelSpec]) -> int:
        previous = self._active
        overridden = self._apply(snapshot, overrides=overrides)
        self._previous = previous
        self._active = snapshot
        self._persisted_snapshot_loaded = True
        self._catalog_degraded_reason = None
        set_model_catalog_ready(True)
        return overridden

    async def rollback_with_persistence(self) -> bool:
        """Roll back the active snapshot and update the shared catalog store."""
        async with self._refresh_lock:
            return await self._rollback_with_persistence_locked()

    async def _rollback_with_persistence_locked(self) -> bool:
        """Commit a rollback target before publishing it in this process."""
        from framework.llm.model_catalog_store import (
            database_catalog_persistence_configured,
            rollback_model_catalog_head,
        )

        database_configured = database_catalog_persistence_configured()
        if database_configured:
            result = await rollback_model_catalog_head(expected_revision=self._database_revision)
            if result is None:
                if self._database_revision <= 1:
                    return False
                raise ModelCatalogRefreshError(
                    "Model catalog rollback could not be committed in the configured global catalog database"
                )
            try:
                target = _catalog_snapshot_from_payload(result.state.payload)
                overrides = self._validate_snapshot_for_publication(target)
            except (KeyError, ValueError, ModelCatalogSnapshotLoadError) as exc:
                raise ModelCatalogRefreshError(f"Committed rollback snapshot is invalid: {exc}") from exc
            self._database_revision = result.state.revision
            self._persisted_snapshot_path = "database:model_catalog_snapshots"
            self._persisted_snapshot_last_error = None
            self._mirror_snapshot_locally(target)
            self._activate_snapshot(target, overrides=overrides)
            self._last_refresh_succeeded_at = result.state.committed_at.isoformat()
            if not result.committed:
                self._last_refresh_error = None
                return False
        else:
            if self._previous is None:
                return False
            target = self._previous
            overrides = self._validate_snapshot_for_publication(target)
            if not self._persist_snapshot(target):
                raise ModelCatalogRefreshError(
                    f"Model catalog rollback could not be durably persisted at {_model_catalog_snapshot_path()}"
                )
            previous = self._active
            self._activate_snapshot(target, overrides=overrides)
            self._previous = previous
        self._last_refresh_error = None
        safe_increment("model_catalog.rollback")
        logger.warning(
            f"Model catalog rolled back to snapshot {target.snapshot_id}",
            event="model_catalog.rollback",
            data={"snapshot_id": target.snapshot_id},
        )
        return True

    def clear(self) -> None:
        """Drop all snapshots and gate catalog lists (tests / kill-switch path)."""
        from framework.llm.model_registry import clear_spec_overrides

        self._active = None
        self._previous = None
        self._persisted_snapshot_loaded = False
        self._persisted_snapshot_path = None
        self._persisted_snapshot_last_error = None
        self._catalog_degraded_reason = None
        self._local_snapshot_mirror_path = None
        self._local_snapshot_mirror_last_error = None
        if config_settings.MODEL_CATALOG_LITELLM_PROJECTION_ENABLED:
            try:
                from framework.llm.model_cost_projection import clear_model_cost_projection

                clear_model_cost_projection()
            except Exception:  # noqa: BLE001
                logger.warning(
                    "Failed to clear the LiteLLM model-cost projection while clearing the catalog",
                    event="model_catalog.litellm_projection_clear_failed",
                    exc_info=True,
                )
        self._litellm_projection_status = None
        self._litellm_projection_error = None
        self._priced_bedrock_model_ids = frozenset()
        self._database_revision = 0
        self._last_refresh_error = None
        self._last_refresh_succeeded_at = None
        clear_spec_overrides()
        set_model_catalog_ready(False)

    def check_snapshot_age(self) -> float | None:
        """Alert — never gate — when the active snapshot outlives its refresh budget.

        Rate cards are immutable and authorize dispatch from their own
        ``effective_from``, so a catalog that stops refreshing is an operations
        problem to page on, not a reason to deny every model of a provider.
        """
        active = self._active
        age_seconds = _snapshot_age_seconds(active.fetched_at) if active is not None else None
        threshold_seconds = float(config_settings.MODEL_CATALOG_REFRESH_INTERVAL_SECONDS * 2)
        if age_seconds is not None and age_seconds <= threshold_seconds:
            return age_seconds
        safe_increment("model_catalog.snapshot_age_exceeded")
        logger.error(
            f"Model catalog snapshot age {age_seconds} exceeds {threshold_seconds}s of allowed staleness; "
            "refreshes are not landing and catalog metadata is drifting from the providers",
            event="model_catalog.snapshot_age_exceeded",
            data={
                "snapshot_id": self.active_snapshot_id,
                "snapshot_age_seconds": age_seconds,
                "threshold_seconds": threshold_seconds,
                "last_refresh_error": self._last_refresh_error,
            },
        )
        return age_seconds

    def status(self) -> dict[str, Any]:
        """Snapshot status plus per-field drift of effective specs vs the code registry."""
        active = self._active
        snapshot_age_seconds = _snapshot_age_seconds(active.fetched_at) if active is not None else None
        refresh_interval = config_settings.MODEL_CATALOG_REFRESH_INTERVAL_SECONDS
        snapshot_stale = active is not None and (
            self._catalog_degraded_reason is not None
            or snapshot_age_seconds is None
            or snapshot_age_seconds > refresh_interval * 2
        )
        drift: list[dict[str, Any]] = []
        if active is not None:
            for canonical_id in get_supported_model_ids():
                code_spec = get_code_model_spec(canonical_id)
                effective_spec = get_model_spec(canonical_id)
                if effective_spec is None or effective_spec is code_spec:
                    continue
                for field in _OVERLAY_FIELDS:
                    code_value = getattr(code_spec, field)
                    effective_value = getattr(effective_spec, field)
                    if effective_value != code_value:
                        drift.append(
                            {
                                "model": canonical_id,
                                "field": field,
                                "code_value": _catalog_json_value(code_value),
                                "effective_value": _catalog_json_value(effective_value),
                                "provenance": active.provenance.get(canonical_id, "code"),
                            }
                        )
        return {
            "auto_refresh_enabled": bool(config_settings.MODEL_CATALOG_AUTO_REFRESH),
            "persisted_snapshot_readable_schema_versions": sorted(_PERSISTED_SNAPSHOT_READABLE_SCHEMA_VERSIONS),
            "persisted_snapshot_write_schema_version": _persisted_snapshot_write_schema_version(),
            "snapshot_active": active is not None,
            "snapshot_id": active.snapshot_id if active is not None else None,
            "source_versions": dict(active.source_versions) if active is not None else {},
            "fetched_at": active.fetched_at if active is not None else None,
            "snapshot_age_seconds": snapshot_age_seconds,
            "snapshot_stale": snapshot_stale,
            "catalog_ready": active is not None,
            "database_revision": self._database_revision,
            "last_refresh_error": self._last_refresh_error,
            "last_refresh_succeeded_at": self._last_refresh_succeeded_at,
            "refresh_interval_seconds": refresh_interval,
            "applied_count": len(active.facts) if active is not None else 0,
            "discovered_count": len(active.discovered) if active is not None else 0,
            "persisted_snapshot_loaded": self._persisted_snapshot_loaded,
            "persisted_snapshot_path": self._persisted_snapshot_path or str(_model_catalog_snapshot_path()),
            "persisted_snapshot_last_error": self._persisted_snapshot_last_error,
            "catalog_degraded_reason": self._catalog_degraded_reason,
            "litellm_projection_enabled": bool(config_settings.MODEL_CATALOG_LITELLM_PROJECTION_ENABLED),
            "litellm_projection": self._litellm_projection_status,
            "litellm_projection_error": self._litellm_projection_error,
            "rollback_available": self._previous is not None or self._database_revision > 1,
            "warnings": list(active.warnings) if active is not None else [],
            "rejected": list(active.rejected) if active is not None else [],
            "drift": drift,
        }

    def model_provenance(self, model_id: str) -> str | None:
        """Return the active snapshot's authoritative metadata source for one model."""
        if self._active is None:
            return None
        canonical_id = get_canonical_model_id(model_id) or model_id
        return self._active.provenance.get(canonical_id)

    def platform_inventory_access(self, model_id: str) -> bool | None:
        """Return an authoritative platform-inventory verdict when one exists.

        The active catalog snapshot is assembled once per refresh, so this is
        an in-memory membership check rather than another provider request.
        ``None`` preserves fail-open behavior when the platform provider did
        not publish a usable inventory. Bedrock is intentionally excluded: its
        region- and credential-scoped discovery feeds the tenant access cache.
        """
        if self._active is None:
            return None
        provider = model_id.partition("/")[0]
        source = _PLATFORM_INVENTORY_SOURCE_BY_MODEL_PROVIDER.get(provider)
        if source is None or self._active.source_versions.get(source, "unavailable") == "unavailable":
            return None
        canonical_id = get_canonical_model_id(model_id) or model_id
        return canonical_id in self._active.available_model_ids

    async def _build_snapshot(self) -> CatalogSnapshot:
        fetched_at = _utc_now_iso()
        # follow_redirects stays False (httpx default, made explicit): a catalog
        # source must never silently redirect fetches to another host — a 3xx
        # fails the refresh and the previous snapshot stays active.
        async with httpx.AsyncClient(timeout=_FETCH_TIMEOUT_SECONDS, follow_redirects=False) as client:
            try:
                raw_map, ref = await _fetch_litellm_map(client)
            except ModelCatalogRefreshError:
                raise
            except Exception as exc:
                raise ModelCatalogRefreshError(f"LiteLLM map fetch failed: {exc}") from exc
            if len(raw_map) < _MIN_LITELLM_MAP_ENTRIES:
                raise ModelCatalogRefreshError(
                    f"LiteLLM map has {len(raw_map)} entries; expected at least {_MIN_LITELLM_MAP_ENTRIES}"
                )
            credential_providers = tuple(
                provider
                for provider in _PLATFORM_CATALOG_CREDENTIAL_PROVIDER_ORDER
                if provider in config_settings.AGENTFLOW_PLATFORM_CATALOG_CREDENTIAL_PROVIDERS
            )
            platform_api_keys: dict[str, str | None] = dict.fromkeys(_PLATFORM_CATALOG_CREDENTIAL_PROVIDER_ORDER)
            if credential_providers:
                platform_api_keys.update(
                    zip(
                        credential_providers,
                        await asyncio.gather(
                            *(
                                resolve_platform_provider_api_key(
                                    provider,
                                    secrets_manager=self._platform_secrets_manager,
                                )
                                for provider in credential_providers
                            )
                        ),
                        strict=True,
                    )
                )
            xai_models = (
                await _fetch_xai_models(client, api_key=platform_api_keys["xai"])
                if "xai" in credential_providers
                else None
            )
            openrouter_models = await _fetch_openrouter_models(
                client,
                api_key=platform_api_keys[OPENROUTER_PROVIDER_ID],
            )
            # Only read when the partition is missing, so it always names the
            # most recent reason OpenRouter could not be applied.
            openrouter_source_error = "OpenRouter's model catalog request did not return a catalog"
            models_dev = await _fetch_models_dev(client)
            try:
                bedrock_price_list = await fetch_bedrock_price_list(client)
            except (BedrockPriceListError, httpx.HTTPError, ValueError) as exc:
                logger.warning(
                    f"AWS Bedrock pricing verification failed: {exc}",
                    event="model_catalog.provider_pricing_unavailable",
                    data={"provider": "bedrock", "error": str(exc)},
                )
                safe_increment("model_catalog.provider_pricing_unavailable", tags=["provider:bedrock"])
                bedrock_price_list = None

        direct_provider_inventories: dict[str, ProviderCatalogSourceResult] = {}
        if any(provider in credential_providers for provider in _DIRECT_INVENTORY_PREFIX):
            try:
                direct_provider_inventories = await asyncio.to_thread(
                    _fetch_direct_provider_inventories,
                    openai_api_key=platform_api_keys["openai"],
                    anthropic_api_key=platform_api_keys["anthropic"],
                    gemini_api_key=platform_api_keys["google"],
                )
            except Exception as exc:  # noqa: BLE001 - source failures retain the committed provider partitions
                logger.warning(
                    f"First-party direct-provider inventory refresh failed: {exc}",
                    event="model_catalog.source_error",
                    data={"source": "direct_provider_inventories"},
                )
                safe_increment("model_catalog.source_error", tags=["source:direct_provider_inventories"])

        canonical_ids = get_supported_model_ids()
        static_model_ids = set(canonical_ids)
        xai_discovered: dict[str, ModelSpec] = {}
        xai_rejections: list[dict[str, Any]] = []
        xai_warnings: list[dict[str, Any]] = []
        xai_available_model_ids: set[str] = set()
        if xai_models is not None:
            xai_discovered, xai_rejections, xai_warnings = _discover_xai_models(
                xai_models,
                raw_map=raw_map,
                fetched_at=fetched_at,
                static_model_ids=static_model_ids,
            )
            xai_available_model_ids = {
                canonical_id
                for canonical_id in canonical_ids
                if canonical_id.startswith("xai/") and _find_xai_entry(canonical_id, xai_models) is not None
            } | set(xai_discovered)
            if not _provider_partition_is_plausible(
                provider_prefix="xai",
                available_model_ids=xai_available_model_ids,
                discovered=xai_discovered,
                active=self._active,
                absolute_floor=_MIN_XAI_MODEL_ENTRIES,
            ):
                xai_models = None
                xai_discovered = {}
                xai_rejections = []
                xai_warnings = []
                xai_available_model_ids = set()

        openrouter_discovered: dict[str, ModelSpec] = {}
        openrouter_rejections: list[dict[str, Any]] = []
        openrouter_warnings: list[dict[str, Any]] = []
        openrouter_available_model_ids: set[str] = set()
        if openrouter_models is not None:
            openrouter_discovered, openrouter_rejections, openrouter_warnings = _discover_openrouter_models(
                openrouter_models,
                fetched_at=fetched_at,
                static_model_ids=static_model_ids,
                litellm_map=raw_map,
            )
            openrouter_available_model_ids = set(
                _openrouter_available_model_ids(
                    openrouter_models,
                    fetched_at=fetched_at,
                    litellm_map=raw_map,
                )
            )
            if not _provider_partition_is_plausible(
                provider_prefix=OPENROUTER_PROVIDER_ID,
                available_model_ids=openrouter_available_model_ids,
                discovered=openrouter_discovered,
                active=self._active,
                absolute_floor=_MIN_OPENROUTER_MODEL_ENTRIES,
            ):
                openrouter_source_error = "OpenRouter's model catalog did not materialize a plausible model partition"
                openrouter_models = None
                openrouter_discovered = {}
                openrouter_rejections = []
                openrouter_warnings = []
                openrouter_available_model_ids = set()

        normalized: dict[str, CatalogFacts] = {}
        provenance: dict[str, str] = dict.fromkeys(canonical_ids, "code")
        for canonical_id in canonical_ids:
            code_spec = get_code_model_spec(canonical_id)
            facts = _litellm_facts(canonical_id, code_spec, raw_map)
            source = (
                "code_pricing+litellm_metadata"
                if facts is not None and code_spec.provider in _LITELLM_METADATA_ONLY_PROVIDERS
                else "litellm"
                if facts is not None
                else "code"
            )
            if xai_models is not None and canonical_id.startswith("xai/"):
                xai_entry = _find_xai_entry(canonical_id, xai_models)
                if xai_entry is not None:
                    merged = _merge_xai_facts(code_spec, facts, xai_entry)
                    if merged is not None and merged is not facts:
                        facts = merged
                        source = "xai"
            if openrouter_models is not None and canonical_id.startswith("openrouter/"):
                # Unparseable reasoning metadata rejects this model's OpenRouter
                # overlay instead of aborting the whole refresh; the model keeps
                # its declared code/LiteLLM facts and the rejection is reported.
                try:
                    openrouter_facts = _openrouter_facts(canonical_id, code_spec, openrouter_models)
                except ValueError as exc:
                    _record_discovery_rejection(
                        openrouter_rejections,
                        source="openrouter",
                        model=canonical_id,
                        kind="invalid_reasoning_metadata",
                        reason=str(exc),
                    )
                    openrouter_facts = None
                if openrouter_facts is not None:
                    facts = openrouter_facts
                    source = "openrouter"
            if facts is None:
                continue
            normalized[canonical_id] = facts
            provenance[canonical_id] = source

        discovered, discovery_rejections, discovery_warnings = _discover_litellm_models(
            raw_map,
            fetched_at=fetched_at,
            static_model_ids=static_model_ids,
        )
        available_model_ids = set(_litellm_available_model_ids(raw_map, canonical_ids, fetched_at=fetched_at)) | set(
            discovered
        )
        direct_inventory_warnings: list[dict[str, Any]] = []
        applied_direct_inventories: set[str] = set()
        effective_direct_inventories = dict(direct_provider_inventories)
        if self._active is not None:
            for provider in _DIRECT_INVENTORY_PREFIX:
                source_key = f"{provider}_inventory"
                if (
                    provider not in effective_direct_inventories
                    and self._active.source_versions.get(source_key, "unavailable") != "unavailable"
                ):
                    effective_direct_inventories[provider] = ProviderCatalogSourceFailure(
                        source=provider,
                        error_type="SourceNotConfigured",
                        error=f"{provider} first-party inventory credentials are not configured",
                        pages_fetched=0,
                    )
        for provider, result in effective_direct_inventories.items():
            if provider not in _DIRECT_INVENTORY_PREFIX:
                continue
            if _apply_direct_provider_inventory(
                provider=provider,
                result=result,
                active=self._active,
                fetched_at=fetched_at,
                static_model_ids=static_model_ids,
                facts=normalized,
                provenance=provenance,
                discovered=discovered,
                available_model_ids=available_model_ids,
                warnings=direct_inventory_warnings,
            ):
                applied_direct_inventories.add(provider)
        discovery_warnings.extend(direct_inventory_warnings)
        if xai_models is not None:
            available_model_ids.difference_update(
                {model_id for model_id in available_model_ids if model_id.startswith("xai/")}
            )
            for model_id in [model_id for model_id in discovered if model_id.startswith("xai/")]:
                del discovered[model_id]
            available_model_ids.update(xai_available_model_ids)
            _merge_discovered_models(
                discovered,
                discovery_rejections,
                incoming=xai_discovered,
                target_warnings=discovery_warnings,
            )
            discovery_rejections.extend(xai_rejections)
            discovery_warnings.extend(xai_warnings)
        elif self._active is not None:
            _replace_with_active_provider_partition(
                active=self._active,
                provider_prefix="xai",
                facts=normalized,
                provenance=provenance,
                discovered=discovered,
                available_model_ids=available_model_ids,
            )
        if openrouter_models is not None:
            # Once the provider's own catalog is available, it owns both
            # existence and discovery for openrouter/* routes. LiteLLM may
            # enrich exact matching routes, but an OpenRouter route that is
            # absent from its API must not survive as a stale LiteLLM model.
            available_model_ids.difference_update(
                {model_id for model_id in available_model_ids if model_id.startswith(f"{OPENROUTER_PROVIDER_ID}/")}
            )
            for model_id in [model_id for model_id in discovered if model_id.startswith(f"{OPENROUTER_PROVIDER_ID}/")]:
                del discovered[model_id]
            available_model_ids.update(openrouter_available_model_ids)
            _merge_discovered_models(
                discovered,
                discovery_rejections,
                incoming=openrouter_discovered,
                target_warnings=discovery_warnings,
            )
            discovery_rejections.extend(openrouter_rejections)
            discovery_warnings.extend(openrouter_warnings)
        else:
            # One source's outage is that source's outage. Every other
            # provider's models and rate cards still commit; OpenRouter's own
            # partition is carried forward from the last committed snapshot and
            # marked as carried forward in the snapshot warnings.
            logger.warning(
                f"OpenRouter catalog source unavailable: {openrouter_source_error}; "
                "retaining its last committed partition and refreshing every other source",
                event="model_catalog.source_error",
                data={"source": OPENROUTER_PROVIDER_ID, "error": openrouter_source_error},
            )
            safe_increment("model_catalog.source_error", tags=[f"source:{OPENROUTER_PROVIDER_ID}"])
            _record_discovery_warning(
                discovery_warnings,
                source=OPENROUTER_PROVIDER_ID,
                model=f"{OPENROUTER_PROVIDER_ID}/*",
                field="catalog",
                kind="source_unavailable",
                reason=openrouter_source_error,
            )
            if self._active is not None:
                _replace_with_active_provider_partition(
                    active=self._active,
                    provider_prefix=OPENROUTER_PROVIDER_ID,
                    facts=normalized,
                    provenance=provenance,
                    discovered=discovered,
                    available_model_ids=available_model_ids,
                )

        priced_ids = [
            cid
            for cid in canonical_ids
            if get_code_model_spec(cid).cost_per_1k_tokens is not None and not cid.startswith("openrouter/")
        ]
        if priced_ids:
            coverage = sum(1 for cid in priced_ids if cid in normalized) / len(priced_ids)
            if coverage < _MIN_PRICED_MODEL_COVERAGE:
                raise ModelCatalogRefreshError(
                    f"Catalog covers {coverage:.0%} of priced allowlisted models; "
                    f"expected at least {_MIN_PRICED_MODEL_COVERAGE:.0%}"
                )

        warnings: list[dict[str, Any]] = list(discovery_warnings)
        rejected: list[dict[str, Any]] = list(discovery_rejections)
        for warning in discovery_warnings:
            logger.warning(
                f"Model catalog disabled an unproven capability for {warning['model']}: "
                f"{warning['kind']} on {warning['field']} ({warning['reason']})",
                event="model_catalog.capability_metadata_warning",
                data=warning,
            )
        final_facts: dict[str, CatalogFacts] = {}
        final_provenance = dict(provenance)
        for canonical_id, facts in normalized.items():
            code_spec = get_code_model_spec(canonical_id)
            effective_spec = get_model_spec(canonical_id)
            if effective_spec is None:
                effective_spec = code_spec
            facts, retentions = _retain_published_cache_rates(canonical_id, code_spec, facts)
            rejection = _validate_model_facts(canonical_id, effective_spec, facts)
            if (
                rejection is not None
                and provenance.get(canonical_id) in {"openrouter", "xai"}
                and rejection.get("kind") in {"zero_rate", "rate_change_exceeds_bounds"}
            ):
                # OpenRouter and xAI publish their own routes' prices, so a
                # price move that trips the bounds check is news, not a bad
                # read: record it and apply the provider's number.
                warnings.append(rejection)
                safe_increment("model_catalog.warning", tags=[f"kind:{rejection['kind']}"])
                logger.info(
                    f"Authoritative provider pricing changed for {canonical_id}: "
                    f"{rejection['kind']} on {rejection['field']}; applying provider rate",
                    event="model_catalog.authoritative_price_anomaly",
                    data={**rejection, "source": provenance[canonical_id]},
                )
                rejection = None
            if rejection is not None:
                if "cost" in str(rejection.get("field", "")) or rejection.get("kind") in {
                    "rate_change_exceeds_bounds",
                    "negative_rate",
                    "invalid_rate",
                }:
                    raise ModelCatalogRefreshError(
                        f"Pricing validation rejected {canonical_id}: {rejection['kind']} on {rejection['field']}"
                    )
                rejected.append(rejection)
                safe_increment("model_catalog.model_rejected", tags=[f"kind:{rejection['kind']}"])
                logger.warning(
                    f"Model catalog rejected new facts for {canonical_id} "
                    f"({rejection['kind']} on {rejection['field']}); keeping currently effective facts",
                    event="model_catalog.model_rejected",
                    data=rejection,
                )
                prior_facts = self._active.facts.get(canonical_id) if self._active is not None else None
                if prior_facts is not None and self._active is not None:
                    final_facts[canonical_id] = prior_facts
                    final_provenance[canonical_id] = self._active.provenance.get(canonical_id, "code")
                else:
                    final_provenance[canonical_id] = "code"
                continue
            reference_rates = _models_dev_rates(canonical_id, code_spec, models_dev) if models_dev is not None else {}
            model_warnings = retentions + _collect_model_warnings(canonical_id, facts, reference_rates)
            for warning in model_warnings:
                safe_increment("model_catalog.warning", tags=[f"kind:{warning['kind']}"])
                logger.info(
                    f"Model catalog non-blocking finding for {canonical_id}: {warning['kind']} on {warning['field']} "
                    f"(reference {warning['code_value']!r}, applied {warning['applied_value']!r})",
                    event="model_catalog.non_blocking_finding",
                    data=warning,
                )
            warnings.extend(model_warnings)
            final_facts[canonical_id] = facts

        for canonical_id, spec in discovered.items():
            final_provenance[canonical_id] = spec.catalog_source or "catalog"
        source_versions = {
            "litellm": ref,
            "aws_bedrock_price_list": (
                bedrock_price_list.source_version if bedrock_price_list is not None else "unavailable"
            ),
            **{
                f"{provider}_inventory": (
                    _source_version([asdict(model) for model in result.models])
                    if provider in applied_direct_inventories and isinstance(result, ProviderCatalogSourceSuccess)
                    else self._active.source_versions.get(f"{provider}_inventory", "unavailable")
                    if self._active is not None
                    else "unavailable"
                )
                for provider, result in effective_direct_inventories.items()
                if provider in _DIRECT_INVENTORY_PREFIX
            },
            "xai": (_source_version(xai_models) if xai_models is not None else "unavailable"),
            "openrouter": (
                _source_version(openrouter_models)
                if openrouter_models is not None
                else self._active.source_versions.get("openrouter", "unavailable")
                if self._active is not None
                else "unavailable"
            ),
            "models_dev": _source_version(models_dev),
        }
        return CatalogSnapshot(
            snapshot_id=_catalog_snapshot_id(source_versions, fetched_at),
            fetched_at=fetched_at,
            facts=final_facts,
            provenance=final_provenance,
            source_versions=source_versions,
            bedrock_rates=bedrock_price_list.rates if bedrock_price_list is not None else (),
            bedrock_rate_source_version=bedrock_price_list.source_version if bedrock_price_list is not None else None,
            discovered=discovered,
            available_model_ids=frozenset(available_model_ids),
            warnings=warnings,
            rejected=rejected,
        )

    def _mirror_snapshot_locally(self, snapshot: CatalogSnapshot) -> bool:
        """Best-effort local LKG mirror for a database-authoritative snapshot."""
        path = _model_catalog_snapshot_path()
        try:
            written_path = _write_persisted_catalog_snapshot(snapshot)
        except (OSError, TypeError, ValueError) as exc:
            self._local_snapshot_mirror_path = str(path)
            self._local_snapshot_mirror_last_error = str(exc)
            safe_increment("model_catalog.snapshot_mirror", tags=["outcome:failed"])
            logger.warning(
                f"Global model catalog snapshot {snapshot.snapshot_id} could not be mirrored locally: {exc}",
                event="model_catalog.snapshot_mirror_failed",
                data={"snapshot_id": snapshot.snapshot_id, "path": str(path)},
            )
            return False
        self._local_snapshot_mirror_path = str(written_path)
        self._local_snapshot_mirror_last_error = None
        safe_increment("model_catalog.snapshot_mirror", tags=["outcome:success"])
        return True

    def _persist_snapshot(self, snapshot: CatalogSnapshot) -> bool:
        try:
            path = _write_persisted_catalog_snapshot(snapshot)
        except (OSError, TypeError, ValueError) as exc:
            self._persisted_snapshot_last_error = str(exc)
            safe_increment("model_catalog.snapshot_persist", tags=["outcome:failed"])
            logger.warning(
                f"Model catalog snapshot {snapshot.snapshot_id} applied but could not be persisted: {exc}",
                event="model_catalog.snapshot_persist_failed",
                data={"snapshot_id": snapshot.snapshot_id, "path": str(_model_catalog_snapshot_path())},
            )
            return False
        self._persisted_snapshot_path = str(path)
        self._persisted_snapshot_last_error = None
        safe_increment("model_catalog.snapshot_persist", tags=["outcome:success"])
        return True

    @staticmethod
    def _overrides_for_snapshot(snapshot: CatalogSnapshot) -> dict[str, ModelSpec]:
        overrides: dict[str, ModelSpec] = {}
        for canonical_id, facts in snapshot.facts.items():
            code_spec = get_code_model_spec(canonical_id)
            changed = {
                field: getattr(facts, field)
                for field in _OVERLAY_FIELDS
                if getattr(facts, field) is not None and getattr(facts, field) != getattr(code_spec, field)
            }
            if changed:
                overrides[canonical_id] = replace(code_spec, **changed)
        return overrides

    def _apply(self, snapshot: CatalogSnapshot, *, overrides: dict[str, ModelSpec] | None = None) -> int:
        """Build full overlaid specs once and install them. Returns override count."""
        resolved_overrides = overrides if overrides is not None else self._overrides_for_snapshot(snapshot)
        set_catalog_model_specs(
            overrides=resolved_overrides,
            discovered=snapshot.discovered,
            available_model_ids=snapshot.available_model_ids,
            snapshot_id=snapshot.snapshot_id,
        )
        self._priced_bedrock_model_ids = frozenset(rate.model for rate in snapshot.bedrock_rates)
        if config_settings.MODEL_CATALOG_LITELLM_PROJECTION_ENABLED:
            try:
                from framework.llm.model_cost_projection import (
                    build_model_cost_projection,
                    install_model_cost_projection,
                )

                projection_status = install_model_cost_projection(build_model_cost_projection(snapshot))
                projection_payload = asdict(projection_status)
                for key, value in projection_payload.items():
                    if isinstance(value, tuple):
                        projection_payload[key] = list(value)
                self._litellm_projection_status = projection_payload
                self._litellm_projection_error = None
            except Exception as exc:  # noqa: BLE001
                # LiteLLM is only a compatibility adapter. A projection
                # failure must not discard the provider-authoritative catalog
                # snapshot or the canonical AgentFlow billing rates.
                self._litellm_projection_error = str(exc)
                logger.warning(
                    f"Model catalog applied but LiteLLM cost projection failed: {exc}",
                    event="model_catalog.litellm_projection_failed",
                    data={"snapshot_id": snapshot.snapshot_id},
                    exc_info=True,
                )
        return len(resolved_overrides)


@cache
def get_model_catalog_service() -> ModelCatalogService:
    """Return the shared per-process ModelCatalogService singleton."""
    return ModelCatalogService()


async def reconcile_persisted_provider_rate_cards() -> tuple[str, ...]:
    """Reconcile standard-list cards from an already validated persisted catalog head."""
    from framework.billing.provider_rate_cards import insert_provider_global_rate_cards
    from framework.llm.model_catalog_store import load_model_catalog_state

    state = await load_model_catalog_state()
    if state is None:
        return ()
    snapshot = _catalog_snapshot_from_payload(state.payload)
    service = ModelCatalogService()
    cards = _provider_rate_cards_for_snapshot(snapshot, overrides=service._overrides_for_snapshot(snapshot))
    await insert_provider_global_rate_cards(cards)
    providers = tuple(sorted(card.provider for card in cards))
    safe_increment("model_catalog.provider_rate_card_reconcile", tags=["outcome:success"])
    logger.info(
        "Reconciled provider standard-list rate cards from the persisted model catalog head",
        event="model_catalog.provider_rate_cards_reconciled",
        data={"snapshot_id": snapshot.snapshot_id, "providers": list(providers)},
    )
    return providers


def has_catalog_rate_card_pricing(model_id: str) -> bool:
    """Expose active multidimensional pricing without flattening it into one rate."""
    return get_model_catalog_service().has_catalog_rate_card_pricing(model_id)


def get_model_catalog_provenance(model_id: str) -> str | None:
    return get_model_catalog_service().model_provenance(model_id)


def get_platform_model_inventory_access(model_id: str) -> bool | None:
    """Return the active platform credential inventory verdict, if known."""
    return get_model_catalog_service().platform_inventory_access(model_id)
