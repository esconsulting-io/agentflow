"""Adapt code-owned ``ModelSpec`` pricing to immutable provider rate cards."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Literal

from framework.billing.execution_charges import require_exact_string
from framework.billing.pricing import (
    conservative_cache_rate,
    select_service_tier_rates,
)
from framework.billing.provider_rate_cards import (
    ProviderRateCard,
    ProviderRateCardMissingEntryError,
    ProviderRateEntry,
)
from framework.llm.model_registry import (
    ModelSpec,
    RateTable,
    get_active_catalog_snapshot_id,
    get_canonical_model_id,
    get_code_catalog_digest,
    get_model_spec,
)

_MODEL_SPEC_CHAT_METERS = {
    "input_tokens": "input",
    "output_tokens": "output",
    "cached_input_tokens": "cached",
    "cache_write_input_tokens": "cache_write",
}
_MODEL_SPEC_CACHE_PROVIDERS = frozenset({"anthropic", "bedrock"})


@dataclass(frozen=True, slots=True)
class _ModelSpecRateTable:
    """One named request-selectable table from a ``ModelSpec`` schedule."""

    service_tier: str
    long_context_tier: str
    rates: RateTable


def _model_spec_cache_write_ttls(spec: ModelSpec) -> frozenset[str]:
    if spec.provider == "anthropic":
        return frozenset({"5m", "1h"})
    if spec.provider == "bedrock" and spec.supports_prompt_caching:
        return spec.supported_prompt_cache_ttls
    return frozenset()


def _model_spec_rate_tables(*, model: str, spec: ModelSpec) -> tuple[_ModelSpecRateTable, ...]:
    """Enumerate every request-selectable rate table represented by a ModelSpec."""
    if spec.cost_per_1k_tokens is None:
        raise ProviderRateCardMissingEntryError(f"ModelSpec {model!r} has no pricing")
    service_tiers = {
        "default",
        "batch",
        *(spec.service_tier_cost_per_1k_tokens or {}),
        *(spec.long_context_service_tier_cost_per_1k_tokens or {}),
    }
    context_tables: list[tuple[str, RateTable, Literal["standard", "long_context"]]] = [
        ("standard", spec.cost_per_1k_tokens, "standard")
    ]
    if spec.long_context_token_threshold is not None and spec.long_context_cost_per_1k_tokens is not None:
        context_tables.append(
            (
                f"above_{spec.long_context_token_threshold}_tokens",
                spec.long_context_cost_per_1k_tokens,
                "long_context",
            )
        )

    selections: list[_ModelSpecRateTable] = []
    for long_context_tier, selected_rates, rate_tier in context_tables:
        for service_tier in sorted(service_tiers):
            try:
                rates, _pricing_kind = select_service_tier_rates(
                    spec_provider=spec.provider,
                    canonical_model_name=model,
                    standard_rates=spec.cost_per_1k_tokens,
                    selected_rates=selected_rates,
                    rate_tier=rate_tier,
                    service_tier=service_tier,
                    service_tier_rates=spec.service_tier_cost_per_1k_tokens,
                    long_context_service_tier_rates=spec.long_context_service_tier_cost_per_1k_tokens,
                )
            except KeyError:
                continue
            selections.append(
                _ModelSpecRateTable(
                    service_tier=service_tier,
                    long_context_tier=long_context_tier,
                    rates=rates,
                )
            )
    return tuple(selections)


def model_spec_rate_card_entries(
    *,
    model: str,
    spec: ModelSpec,
) -> tuple[ProviderRateEntry, ...]:
    """Materialize the published ModelSpec schedule as rate-card entries."""
    requested_model = require_exact_string(model, field_name="model")
    exact_model = get_canonical_model_id(requested_model) or requested_model
    if spec.cost_per_1k_tokens is None:
        raise ProviderRateCardMissingEntryError(f"ModelSpec {exact_model!r} has no pricing")

    entries: list[ProviderRateEntry] = []

    def add_rates(rates: RateTable, *, service_tier: str, long_context_tier: str) -> None:
        for meter, bucket in _MODEL_SPEC_CHAT_METERS.items():
            rate = rates.get(bucket)
            if rate is None:
                continue
            dimensions = {
                "service_tier": service_tier,
                "long_context_tier": long_context_tier,
            }
            cache_ttls = _model_spec_cache_write_ttls(spec)
            if meter == "cache_write_input_tokens" and spec.provider in _MODEL_SPEC_CACHE_PROVIDERS and cache_ttls:
                for cache_ttl in sorted(cache_ttls):
                    ttl_rate = rates.get("input") if cache_ttl == "1h" else rate
                    if ttl_rate is None:
                        continue
                    entries.append(
                        ProviderRateEntry(
                            model=exact_model,
                            operation="chat_completion",
                            meter=meter,
                            unit="token",
                            unit_size=Decimal(1000),
                            unit_price=(
                                conservative_cache_rate("cache_write", input_rate=ttl_rate)
                                if cache_ttl == "1h"
                                else ttl_rate
                            ),
                            dimensions={**dimensions, "cache_ttl": cache_ttl},
                        )
                    )
                continue
            entries.append(
                ProviderRateEntry(
                    model=exact_model,
                    operation="chat_completion",
                    meter=meter,
                    unit="token",
                    unit_size=Decimal(1000),
                    unit_price=rate,
                    dimensions=dimensions,
                )
            )

    for table in _model_spec_rate_tables(model=exact_model, spec=spec):
        add_rates(table.rates, service_tier=table.service_tier, long_context_tier=table.long_context_tier)
    return tuple(entries)


def published_catalog_rate_card(*, model: str, provider: str, effective_at: datetime) -> ProviderRateCard:
    """Return the active catalog's published per-token prices for ``model``.

    Receipt-settled providers (OpenRouter) are charged from the provider's
    receipt; these prices only size the admission hold. The active catalog
    carries the router's own published per-model prices, including models it
    discovered that the code catalog has never seen.

    Raises:
        ProviderRateCardMissingEntryError: The catalog publishes no price for ``model``.
    """
    canonical_model = get_canonical_model_id(model) or model
    spec = get_model_spec(canonical_model)
    if spec is None:
        raise ProviderRateCardMissingEntryError(f"Model catalog has no entry for {canonical_model!r}")
    entries = model_spec_rate_card_entries(model=canonical_model, spec=spec)
    snapshot_id = get_active_catalog_snapshot_id()
    source_version = snapshot_id if snapshot_id is not None else f"code:{get_code_catalog_digest()}"
    return ProviderRateCard(
        rate_card_id=f"model-catalog:{source_version}:{canonical_model}:chat_completion",
        billing_scope_id=None,
        provider=provider,
        source="model_catalog",
        source_version=source_version,
        currency="USD",
        effective_from=effective_at,
        entries=entries,
    )
