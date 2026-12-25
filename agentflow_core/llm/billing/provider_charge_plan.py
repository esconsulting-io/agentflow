"""Capture authorized provider pricing and billing identity before dispatch."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
import itertools
from typing import Any, Literal

from agentflow_core.llm.billing.bedrock_billing_dimensions import BedrockBillingDimensionError, bedrock_pricing_model_id
from agentflow_core.llm.billing.code_pricing import code_catalog_rate_card
from agentflow_core.llm.billing.errors import LLMUsageAccountingError, ModelPricingMissingError
from agentflow_core.llm.billing.extension_model_pricing_authority import (
    ExtensionModelPricingNotEffectiveError,
    ExtensionModelPricingProvenanceMismatchError,
    build_extension_model_spec_rate_card,
    select_extension_model_pricing_authority,
)
from agentflow_core.llm.billing.provider_rate_cards import (
    DYNAMIC_PROVIDER_RATE_DIMENSIONS,
    ProviderRateCard,
    ProviderRateCardPricingError,
    price_provider_rate_card,
)
from agentflow_core.llm.billing.provider_receipts import requires_exact_provider_cost_receipt
from agentflow_core.llm.model_registry import get_canonical_model_id, get_model_provider, get_model_spec
from agentflow_core.llm.tenant_resolver import tenant_model_resolver as get_tenant_llm_service
from agentflow_core.provider_catalog.provider_ids import BEDROCK_PROVIDER_ID


@dataclass(frozen=True, slots=True)
class ProviderChargePlan:
    """Immutable billing identity and optional captured provider rate card."""

    installation_id: str | None
    billing_scope_id: str
    credential_version_id: str
    provider: str
    operation: str
    effective_at: datetime
    request_dimensions: Mapping[str, str]
    rate_card: ProviderRateCard | None = None
    # The single prompt-cache TTL this request's cache_control markers asked
    # for, read from the markers placed at the dispatch boundary. Settlement prices an
    # aggregate cache-write with no provider TTL split at this TTL. ``None``
    # (mixed markers, or a path that emits none) leaves such a charge unknown.
    requested_cache_write_ttl: str | None = None
    pricing_authority: Literal["provider_rate_card", "extension_model_spec"] = "provider_rate_card"
    extension_pricing_digest: str | None = None
    requires_price_snapshot: bool = False

    @property
    def rate_card_id(self) -> str | None:
        return self.rate_card.rate_card_id if self.rate_card is not None else None


def _preflight_provider_rate_card(
    *,
    rate_card: ProviderRateCard,
    model: str,
    operation: str,
    request_dimensions: Mapping[str, str],
    preserve_exact_bedrock_model: bool = False,
) -> dict[str, str]:
    """Prove every meter that must be exactly priceable is, before dispatch.

    ``input_tokens`` and ``output_tokens`` are mandatory: no other published
    number bounds them, so a card without them cannot price the request at all
    and the request must not go out. The cache meters are deliberately not
    mandatory -- a card carries no entry for an operation the provider publishes
    no rate for, and settlement bounds those tokens at their conservative
    ceiling and flags the charge. Requiring them here would refuse dispatch for
    every model whose provider simply does not sell cache creation.
    """
    priced_model = (
        bedrock_pricing_model_id(model)
        if get_model_provider(model, default=None) == BEDROCK_PROVIDER_ID and not preserve_exact_bedrock_model
        else get_canonical_model_id(model) or model
    )
    operation_entries = rate_card.entries_for_model_operation(priced_model, operation)
    meters = {entry.meter for entry in operation_entries}
    mandatory_meters = {
        "chat_completion": {"input_tokens", "output_tokens"},
        "embedding": {"input_tokens"},
        "tts": {"input_characters"},
        "image_generation": {"input_tokens", "output_tokens", "output_image_tokens"},
    }.get(operation, set())
    if operation == "rerank":
        rerank_meters = meters & {"input_tokens", "search_queries"}
        if not rerank_meters:
            raise ModelPricingMissingError(model)
        mandatory_meters.update(rerank_meters)
    if not mandatory_meters.issubset(meters):
        raise ModelPricingMissingError(model)

    resolved_dimensions = dict(request_dimensions)
    if "service_tier" not in resolved_dimensions and any(
        entry.dimensions.get("service_tier") == "default"
        for entry in operation_entries
        if entry.meter in mandatory_meters
    ):
        resolved_dimensions["service_tier"] = "default"
    try:
        while True:
            additions: dict[str, str] = {}
            for meter in mandatory_meters:
                candidates = tuple(
                    entry
                    for entry in operation_entries
                    if entry.meter == meter
                    and all(
                        key not in resolved_dimensions or resolved_dimensions[key] == value
                        for key, value in entry.dimensions.items()
                    )
                )
                if not candidates:
                    raise ModelPricingMissingError(model)
                if any(
                    all(
                        key in resolved_dimensions or key in DYNAMIC_PROVIDER_RATE_DIMENSIONS
                        for key in entry.dimensions
                    )
                    for entry in candidates
                ):
                    continue
                unresolved_assignments = {
                    tuple(
                        sorted(
                            (key, value)
                            for key, value in entry.dimensions.items()
                            if key not in resolved_dimensions and key not in DYNAMIC_PROVIDER_RATE_DIMENSIONS
                        )
                    )
                    for entry in candidates
                }
                if len(unresolved_assignments) != 1:
                    raise ModelPricingMissingError(model)
                for key, value in next(iter(unresolved_assignments)):
                    if key in additions and additions[key] != value:
                        raise ModelPricingMissingError(model)
                    additions[key] = value
            if not additions:
                break
            resolved_dimensions.update(additions)

        dynamic_values: dict[str, set[str]] = {}
        for entry in operation_entries:
            if entry.meter in mandatory_meters and all(
                key not in resolved_dimensions or resolved_dimensions[key] == value
                for key, value in entry.dimensions.items()
            ):
                for key, value in entry.dimensions.items():
                    if key in DYNAMIC_PROVIDER_RATE_DIMENSIONS and key not in resolved_dimensions:
                        dynamic_values.setdefault(key, set()).add(value)
        dynamic_keys = sorted(dynamic_values)
        dynamic_combinations = itertools.product(*(sorted(dynamic_values[key]) for key in dynamic_keys))
        for combination in dynamic_combinations:
            dimensions = {**resolved_dimensions, **dict(zip(dynamic_keys, combination, strict=True))}
            for meter in mandatory_meters:
                price_provider_rate_card(
                    rate_card=rate_card,
                    model=priced_model,
                    operation=operation,
                    request_dimensions=dimensions,
                    meter_quantities={meter: Decimal(0)},
                )
    except ProviderRateCardPricingError as exc:
        raise ModelPricingMissingError(model) from exc
    return resolved_dimensions


def _code_catalog_rate_card(*, model: str, provider: str, operation: str = "chat_completion") -> ProviderRateCard:
    try:
        return code_catalog_rate_card(model=model, provider=provider, operation=operation)
    except (KeyError, ProviderRateCardPricingError) as exc:
        raise ModelPricingMissingError(model) from exc


async def capture_provider_charge_plan(
    *,
    model: str,
    operation: str,
    credentials: Any,
    effective_at: datetime,
    request_dimensions: Mapping[str, str] | None = None,
    requested_cache_write_ttl: str | None = None,
    tenant_id: str | None = None,
    native_compaction: bool = False,
) -> ProviderChargePlan:
    """Capture the immutable rate schedule in effect before provider dispatch.

    Native compaction has token usage but no exact cost receipt, including on
    xAI. Its captured catalog rate card governs settlement; ordinary requests
    to receipt-authoritative providers still require the original receipt.
    """
    billing_scope_id = getattr(credentials, "billing_scope_id", None)
    credential_version_id = getattr(credentials, "credential_version_id", None)
    if not isinstance(billing_scope_id, str) or not billing_scope_id:
        raise LLMUsageAccountingError("Resolved provider credentials omitted billing_scope_id")
    if not isinstance(credential_version_id, str) or not credential_version_id:
        raise LLMUsageAccountingError("Resolved provider credentials omitted credential_version_id")
    if effective_at.tzinfo is None or effective_at.utcoffset() is None:
        raise ValueError("Provider charge plan effective_at must be timezone-aware")
    provider = get_model_provider(model)
    if not provider:
        raise LLMUsageAccountingError(f"Cannot identify provider billing scope for model {model!r}")
    dimensions = dict(request_dimensions or {})
    if any(type(key) is not str or type(value) is not str or not key or not value for key, value in dimensions.items()):
        raise ValueError("Provider charge plan dimensions must be non-empty strings")

    canonical_model = get_canonical_model_id(model) or model
    try:
        extension_selection = select_extension_model_pricing_authority(
            model_id=canonical_model,
            operation=operation,
            effective_at=effective_at,
        )
    except ExtensionModelPricingNotEffectiveError as exc:
        raise ModelPricingMissingError(model) from exc
    extension_owned_bedrock_pricing = extension_selection is not None
    # Set exactly when the extension's model spec is the pricing authority.
    extension_provenance = (
        extension_selection.provenance
        if extension_selection is not None and extension_selection.authority == "extension_model_spec"
        else None
    )
    use_extension_pricing = extension_provenance is not None
    rate_card = None
    if extension_owned_bedrock_pricing:
        if not tenant_id:
            raise LLMUsageAccountingError("Extension-owned Bedrock dispatch requires a tenant_id")
        credential_mode = getattr(credentials, "billing_scope_kind", None)
        if credential_mode not in {"platform", "byo"}:
            raise LLMUsageAccountingError("Extension-owned Bedrock dispatch requires an exact credential mode")
        # This control-plane probe proves that the exact inference profile is
        # active and visible to the same credential version that will pay for
        # the request. It is deliberately not described as InvokeModel
        # authorization: AWS evaluates that separate permission only when the
        # runtime request is made.
        try:
            accessible_ids = await get_tenant_llm_service().get_bedrock_accessible_model_ids(
                tenant_id,
                model_ids=[canonical_model],
                credential_mode=credential_mode,
                resolved_credentials=credentials,
            )
        except Exception as exc:
            raise LLMUsageAccountingError(
                f"Exact Bedrock inference-profile discovery could not be verified for {canonical_model!r}"
            ) from exc
        if canonical_model not in accessible_ids:
            raise LLMUsageAccountingError(
                f"Exact Bedrock inference profile is not active or visible for {canonical_model!r}"
            )
    if extension_provenance is not None:
        try:
            rate_card = build_extension_model_spec_rate_card(
                model_id=canonical_model,
                operation=operation,
                provenance=extension_provenance,
            )
        except ExtensionModelPricingProvenanceMismatchError as exc:
            raise ModelPricingMissingError(model) from exc
        if rate_card is None:
            raise ModelPricingMissingError(model)
    elif native_compaction or not requires_exact_provider_cost_receipt(model):
        rate_card = _code_catalog_rate_card(model=model, provider=provider, operation=operation)
    if rate_card is not None:
        dimensions = _preflight_provider_rate_card(
            rate_card=rate_card,
            model=model,
            operation=operation,
            request_dimensions=dimensions,
            preserve_exact_bedrock_model=use_extension_pricing,
        )
    if provider == BEDROCK_PROVIDER_ID and operation == "chat_completion":
        if rate_card is None:
            raise ModelPricingMissingError(model)
        dispatch_spec = get_model_spec(model)
        if dispatch_spec is None:
            raise ModelPricingMissingError(model)
        try:
            priced_model = canonical_model if use_extension_pricing else bedrock_pricing_model_id(model)
            standard_dimensions = {**dimensions, "long_context_tier": "standard"}
            required_meters = [
                ("input_tokens", standard_dimensions),
                ("output_tokens", standard_dimensions),
                ("cached_input_tokens", standard_dimensions),
            ]
            required_meters.extend(
                ("cache_write_input_tokens", {**standard_dimensions, "cache_ttl": ttl})
                for ttl in sorted(dispatch_spec.supported_prompt_cache_ttls)
            )
            for meter, meter_dimensions in required_meters:
                price_provider_rate_card(
                    rate_card=rate_card,
                    model=priced_model,
                    operation=operation,
                    request_dimensions=meter_dimensions,
                    meter_quantities={meter: Decimal(1)},
                )
        except (KeyError, BedrockBillingDimensionError, ProviderRateCardPricingError) as exc:
            raise ModelPricingMissingError(model) from exc

    charge_plan = ProviderChargePlan(
        installation_id=None,
        billing_scope_id=billing_scope_id,
        credential_version_id=credential_version_id,
        provider=provider,
        operation=operation,
        effective_at=effective_at,
        request_dimensions=dimensions,
        rate_card=rate_card,
        requested_cache_write_ttl=requested_cache_write_ttl,
        pricing_authority="extension_model_spec" if use_extension_pricing else "provider_rate_card",
        extension_pricing_digest=(extension_provenance.content_digest if extension_provenance is not None else None),
        requires_price_snapshot=extension_owned_bedrock_pricing,
    )
    return charge_plan
