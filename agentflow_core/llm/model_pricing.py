"""Content-addressed production pricing contracts for extension-owned models."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, overload

from agentflow_core.artifacts.json_contract import canonical_json_hash
from agentflow_core.exceptions import ExtensionContributionError
from agentflow_core.llm.model_registry import serialize_rate_table
from agentflow_core.utils.validation import is_exact_str

if TYPE_CHECKING:
    from agentflow_core.llm.model_registry import ModelSpec

_EXTENSION_MODEL_PRICING_SCHEMA = "extension-model-pricing/v1"
_PRICING_RATE_BUCKETS = frozenset({"input", "output", "cached", "cache_write"})
_PricingRate = Decimal | str | int | float | None


class ExtensionModelPricingContributionError(ExtensionContributionError):
    """Raised when an extension's production pricing declaration is invalid."""


@dataclass(frozen=True, slots=True)
class ExtensionModelPricingSource:
    """Extension-owned facts authorizing one exact model for production pricing."""

    source_artifact: str
    effective_at: datetime
    source_version: str


@dataclass(frozen=True, slots=True)
class ExtensionModelPricingProvenance:
    """Validated, content-addressed production pricing authority for one model."""

    policy_id: str
    model_id: str
    source_artifact: str
    effective_at: datetime
    source_version: str
    content_digest: str


def _validate_pricing_rate_table(
    *,
    model_id: str,
    field_name: str,
    rates: Mapping[str, _PricingRate] | None,
    required: bool,
) -> None:
    if rates is None:
        if required:
            raise ExtensionModelPricingContributionError(
                f"production ModelSpec pricing for {model_id!r} requires {field_name}"
            )
        return
    if set(rates) != _PRICING_RATE_BUCKETS or any(rates[bucket] is None for bucket in _PRICING_RATE_BUCKETS):
        raise ExtensionModelPricingContributionError(
            f"production ModelSpec pricing for {model_id!r} requires a complete {field_name} "
            "with non-null input/output/cached/cache_write buckets"
        )


@overload
def _normalized_rate_table(rates: None) -> None: ...


@overload
def _normalized_rate_table(rates: Mapping[str, _PricingRate]) -> dict[str, str | None]: ...


def _normalized_rate_table(rates: Mapping[str, _PricingRate] | None) -> dict[str, str | None] | None:
    if rates is None:
        return None

    return serialize_rate_table({bucket: rates[bucket] for bucket in sorted(_PRICING_RATE_BUCKETS)})


def _normalized_tier_tables(
    tables: Mapping[str, Mapping[str, _PricingRate]] | None,
) -> dict[str, dict[str, str | None]] | None:
    if tables is None:
        return None
    return {tier: _normalized_rate_table(tables[tier]) for tier in sorted(tables)}


def build_extension_model_pricing_provenance(
    *,
    policy_id: str,
    model_id: str,
    spec: ModelSpec,
    source: ExtensionModelPricingSource,
) -> ExtensionModelPricingProvenance:
    for field_name in ("source_artifact", "source_version"):
        if not is_exact_str(getattr(source, field_name)):
            raise ExtensionModelPricingContributionError(f"{field_name} must be a non-empty trimmed string")
    if not isinstance(source.effective_at, datetime) or source.effective_at.utcoffset() is None:
        raise ExtensionModelPricingContributionError("effective_at must be a timezone-aware datetime")

    _validate_pricing_rate_table(
        model_id=model_id,
        field_name="cost_per_1k_tokens",
        rates=spec.cost_per_1k_tokens,
        required=True,
    )
    _validate_pricing_rate_table(
        model_id=model_id,
        field_name="long_context_cost_per_1k_tokens",
        rates=spec.long_context_cost_per_1k_tokens,
        required=False,
    )
    for field_name, tables in (
        ("service_tier_cost_per_1k_tokens", spec.service_tier_cost_per_1k_tokens),
        ("long_context_service_tier_cost_per_1k_tokens", spec.long_context_service_tier_cost_per_1k_tokens),
    ):
        if tables is not None:
            for tier, rates in tables.items():
                _validate_pricing_rate_table(
                    model_id=model_id,
                    field_name=f"{field_name}.{tier}",
                    rates=rates,
                    required=True,
                )

    effective_at = source.effective_at.astimezone(UTC)
    payload = {
        "schema_version": _EXTENSION_MODEL_PRICING_SCHEMA,
        "policy_id": policy_id,
        "model_id": model_id,
        "provider": spec.provider,
        "source_artifact": source.source_artifact,
        "source_version": source.source_version,
        "effective_at": effective_at.isoformat().replace("+00:00", "Z"),
        "currency": "USD",
        "rate_unit": "per_1k_tokens",
        "context_window": spec.context_window,
        "max_tokens": spec.max_tokens,
        "schedule": {
            "cost_per_1k_tokens": _normalized_rate_table(spec.cost_per_1k_tokens),
            "long_context_token_threshold": spec.long_context_token_threshold,
            "long_context_cost_per_1k_tokens": _normalized_rate_table(spec.long_context_cost_per_1k_tokens),
            "service_tier_cost_per_1k_tokens": _normalized_tier_tables(spec.service_tier_cost_per_1k_tokens),
            "long_context_service_tier_cost_per_1k_tokens": _normalized_tier_tables(
                spec.long_context_service_tier_cost_per_1k_tokens
            ),
            "supports_prompt_caching": spec.supports_prompt_caching,
            "supported_prompt_cache_ttls": sorted(spec.supported_prompt_cache_ttls),
        },
    }
    return ExtensionModelPricingProvenance(
        policy_id=policy_id,
        model_id=model_id,
        source_artifact=source.source_artifact,
        effective_at=effective_at,
        source_version=source.source_version,
        content_digest=canonical_json_hash(payload),
    )


__all__ = [
    "ExtensionModelPricingContributionError",
    "ExtensionModelPricingProvenance",
    "ExtensionModelPricingSource",
    "build_extension_model_pricing_provenance",
]
