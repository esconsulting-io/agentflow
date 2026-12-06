"""Price observed provider usage against the captured charge plan and immutable receipt."""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
import re
from typing import Any

from framework.billing.bedrock_billing_dimensions import bedrock_pricing_model_id
from framework.billing.errors import (
    LLMUsageAccountingError,
    ModelPricingMissingError,
    ProviderBillableUsageMissingError,
    ProviderChargeUnknownError,
    ProviderCostReceiptMissingError,
    ProviderServiceTierMissingError,
)
from framework.billing.execution_charges import (
    BillableLineItem,
    ExecutionCharge,
    as_estimated_ceiling,
    canonical_decimal,
)
from framework.billing.pricing import (
    CacheBucket,
    CostBreakdown,
    apply_provider_reported_total_cost,
    conservative_cache_rate,
)
from framework.billing.provider_charge_plan import ProviderChargePlan
from framework.billing.provider_rate_cards import (
    ProviderRateCard,
    ProviderRateCardMissingEntryError,
    ProviderRateCardModelResolutionError,
    ProviderRateCardPricingError,
    canonical_provider_rate_card_model_id,
    price_provider_rate_card,
)
from framework.billing.provider_receipts import (
    InvalidProviderCostReceiptError,
    ProviderCostReceipt,
    pricing_basis_for_usage,
    provider_cost_receipt,
    provider_for_model,
    requires_exact_provider_cost_receipt,
    with_openrouter_receipt,
)
from framework.billing.usage_recording import CostAmount, _decimal_cost
from framework.llm._prompt_cache import _cache_write_quantities_for_pricing
from framework.llm.model_registry import get_canonical_model_id
from framework.llm.provider_ids import BEDROCK_PROVIDER_ID
from framework.llm.usage_helpers import TokenUsage, usage_field
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


def response_model_name(result: Any, requested_model: str) -> str:
    """Return the provider-reported model when present, otherwise the requested model."""
    provider_model = usage_field(result, "model")
    if isinstance(provider_model, str) and provider_model:
        return provider_model
    return requested_model


def rate_card_accounting_model_name(
    model: str,
    *,
    charge_plan: ProviderChargePlan | None,
) -> str:
    """Resolve served-model evidence within the request's captured rate card."""
    if charge_plan is None or charge_plan.rate_card is None:
        return model
    candidate = model
    if charge_plan.rate_card.provider == BEDROCK_PROVIDER_ID:
        # LiteLLM returns AWS-native profile IDs without its routing prefix.
        # Use the captured provider, not registry inference from response text.
        qualified_model = model if "/" in model else f"bedrock/{model}"
        candidate = bedrock_pricing_model_id(qualified_model)
        if charge_plan.pricing_authority == "extension_model_spec":
            candidate = get_canonical_model_id(qualified_model) or qualified_model
    try:
        return canonical_provider_rate_card_model_id(
            rate_card=charge_plan.rate_card,
            model=candidate,
            operation=charge_plan.operation,
        )
    except ProviderRateCardModelResolutionError as exc:
        raise ModelPricingMissingError(model) from exc


def read_provider_service_tier(result: Any) -> str | None:
    provider_tier = usage_field(result, "service_tier")
    if not isinstance(provider_tier, str) or not provider_tier:
        provider_tier = usage_field(usage_field(result, "usage"), "service_tier")
    if isinstance(provider_tier, str) and provider_tier:
        return provider_tier
    return None


def response_service_tier(result: Any, requested_service_tier: str | None) -> str | None:
    """Return the tier to price with: provider-reported tier, then requested tier."""
    provider_tier = read_provider_service_tier(result)
    if provider_tier is not None:
        return provider_tier
    return requested_service_tier


def service_tier_for_exact_accounting(
    *,
    model: str,
    charge_plan: ProviderChargePlan | None,
    requested_service_tier: str | None,
    provider_reported_service_tier: str | None,
) -> str | None:
    if provider_reported_service_tier is not None:
        return provider_reported_service_tier
    if charge_plan is not None and charge_plan.rate_card is not None:
        requested = (requested_service_tier or "default").lower()
        if requested == "auto":
            raise ProviderServiceTierMissingError(model)
    return requested_service_tier


def require_rate_card_provider_usage(
    *,
    model: str,
    usage: Any,
    charge_plan: ProviderChargePlan | None,
    receipt: ProviderCostReceipt | None,
) -> None:
    if receipt is not None or charge_plan is None or charge_plan.rate_card is None:
        return
    input_count = usage_field(usage, "prompt_tokens")
    if input_count is None:
        input_count = usage_field(usage, "input_tokens")
    output_count = usage_field(usage, "completion_tokens")
    if output_count is None:
        output_count = usage_field(usage, "output_tokens")
    if input_count is None or output_count is None:
        raise ProviderBillableUsageMissingError(model)


def sum_costs(*amounts: CostAmount) -> Decimal:
    """Add cost components without a binary-float round trip."""
    return sum((_decimal_cost(amount) for amount in amounts), Decimal(0))


def provider_cost_receipt_or_none(
    *,
    requested_model_name: str,
    result: Any | None = None,
    usage: Any | None = None,
) -> ProviderCostReceipt | None:
    """Return the provider receipt, failing closed when it is malformed."""
    try:
        return provider_cost_receipt(
            requested_model_name=requested_model_name,
            result=result,
            usage=usage,
        )
    except InvalidProviderCostReceiptError as exc:
        logger.error(
            f"Provider returned an invalid exact cost receipt for model '{requested_model_name}'",
            event="llm.cost_computation.provider_receipt_invalid",
            data={"model": requested_model_name},
        )
        raise ProviderCostReceiptMissingError(requested_model_name) from exc


def provider_cost_receipt_or_default(
    *,
    requested_model_name: str,
    result: Any | None = None,
    usage: Any | None = None,
) -> ProviderCostReceipt | None:
    """Probe for a receipt without failing the turn on a malformed one.

    Callers that only need to know whether the provider priced the request
    use this. Whether a missing or malformed receipt is fatal is decided where
    the charge is actually priced, so it can degrade to a flagged ceiling
    instead of discarding spend the provider has already taken.
    """
    try:
        return provider_cost_receipt_or_none(
            requested_model_name=requested_model_name,
            result=result,
            usage=usage,
        )
    except ProviderCostReceiptMissingError:
        return None


def captured_rate_card_dimensions(
    *,
    charge_plan: ProviderChargePlan,
    model: str,
    service_tier: str | None,
    billable_input_tokens: int,
    cache_write_tokens: int,
    cache_write_ttl: str | None,
) -> dict[str, str]:
    """Derive final dimensions only from request facts and the captured card."""
    rate_card = charge_plan.rate_card
    if rate_card is None:
        return dict(charge_plan.request_dimensions)
    normalized_service_tier = (service_tier or "default").lower()
    if normalized_service_tier in {"default", "auto", "standard"}:
        normalized_service_tier = "default"
    dimensions = {
        **charge_plan.request_dimensions,
        "service_tier": normalized_service_tier,
    }
    long_context_thresholds: list[tuple[int, str]] = []
    has_standard_tier = False
    cache_ttl_required = False
    for entry in rate_card.entries_for_model_operation(model, charge_plan.operation):
        tier = entry.dimensions.get("long_context_tier")
        if tier == "standard":
            has_standard_tier = True
        elif tier is not None and (match := re.fullmatch(r"above_(\d+)_tokens", tier)):
            long_context_thresholds.append((int(match.group(1)), tier))
        if entry.meter == "cache_write_input_tokens" and "cache_ttl" in entry.dimensions:
            cache_ttl_required = True
    eligible_tiers = [item for item in long_context_thresholds if billable_input_tokens > item[0]]
    if eligible_tiers:
        dimensions["long_context_tier"] = max(eligible_tiers)[1]
    elif has_standard_tier:
        dimensions["long_context_tier"] = "standard"
    if cache_write_tokens > 0 and cache_ttl_required:
        if cache_write_ttl is None:
            raise LLMUsageAccountingError("Cache-write pricing requires an exact cache_ttl dimension")
        dimensions["cache_ttl"] = cache_write_ttl
    return dimensions


def _card_input_rate(
    *,
    rate_card: ProviderRateCard,
    model: str,
    operation: str,
    request_dimensions: Mapping[str, str],
) -> BillableLineItem:
    """Read the captured card's published input rate (price and unit size) for these dimensions."""
    probe = price_provider_rate_card(
        rate_card=rate_card,
        model=model,
        operation=operation,
        request_dimensions=request_dimensions,
        meter_quantities={"input_tokens": Decimal(1)},
    )
    return probe.lines[0]


def _ceiling_cache_charge(
    *,
    rate_card: ProviderRateCard,
    model: str,
    operation: str,
    request_dimensions: Mapping[str, str],
    input_dimensions: Mapping[str, str],
    bucket: CacheBucket,
    meter: str,
    quantity: int,
) -> ExecutionCharge:
    """Bound a cache bucket the captured card does not publish, as a flagged ceiling.

    A rate card asserts exact prices, so it carries no entry for an operation the
    provider publishes no rate for. The bucket is bounded at its conservative
    ceiling over the card's own input rate and marked ``estimated_ceiling``; such
    a charge is never settled as spend (the attempt stays ``unknown`` with its
    hold retained).
    """
    input_line = _card_input_rate(
        rate_card=rate_card,
        model=model,
        operation=operation,
        request_dimensions=input_dimensions,
    )
    input_rate = input_line.unit_price
    unit_price = conservative_cache_rate(bucket, input_rate=input_rate)
    unit_size = input_line.unit_size
    amount = Decimal(quantity) * unit_price / unit_size
    logger.warning(
        f"Captured rate card {rate_card.rate_card_id!r} publishes no {meter} rate for {model!r}; "
        f"billing {quantity} tokens at the conservative ceiling instead of failing after the spend",
        event="billing.cache_rate_estimated",
        data={
            "model": model,
            "bucket": bucket,
            "tokens": quantity,
            "rate_card_id": rate_card.rate_card_id,
            "substitute_rate_per_1k": canonical_decimal(unit_price),
            "input_rate_per_1k": canonical_decimal(input_rate),
        },
    )
    return ExecutionCharge(
        source="estimated_ceiling",
        source_reference=rate_card.rate_card_id,
        currency=rate_card.currency,
        lines=(
            BillableLineItem(
                meter=meter,
                quantity=Decimal(quantity),
                unit="token",
                unit_size=unit_size,
                unit_price=unit_price,
                amount=amount,
                dimensions=dict(request_dimensions),
            ),
        ),
        total=amount,
    )


def _provider_receipt_breakdown(
    provider_reported_cost: ProviderCostReceipt,
    *,
    provider: str,
    requested_model_name: str,
    observed_model_name: str,
    service_tier: str | None,
    result: Any | None,
    usage: Any | None,
) -> CostBreakdown:
    """Charge exactly the provider-reported total for a receipt-authoritative model."""
    pricing_version = f"provider-receipt:{provider_reported_cost.source}"
    breakdown: CostBreakdown = {
        "input_cost_usd": Decimal(0),
        "output_cost_usd": Decimal(0),
        "cached_cost_usd": Decimal(0),
        "cache_write_cost_usd": Decimal(0),
        "total_cost_usd": Decimal(0),
        "pricing_version": pricing_version,
        "pricing_basis": {
            "model_name": requested_model_name,
            "provider": provider,
            "service_tier": service_tier or "default",
            "pricing_version": pricing_version,
            "pricing_source": "provider_receipt",
            "cost_source": "provider_reported_total",
        },
        "execution_charge": ExecutionCharge(
            source="provider_receipt",
            source_reference=provider_reported_cost.reference or provider_reported_cost.source,
            lines=(
                BillableLineItem(
                    meter="provider_request_total",
                    quantity=Decimal(1),
                    unit="request",
                    unit_size=Decimal(1),
                    unit_price=Decimal(0),
                    amount=Decimal(0),
                    dimensions={"model_name": requested_model_name, "provider": provider},
                ),
            ),
            total=Decimal(0),
        ),
    }
    apply_provider_reported_total_cost(
        breakdown,
        total_cost_usd=provider_reported_cost.total_cost_usd,
        source=provider_reported_cost.source,
        reference=provider_reported_cost.reference,
    )
    breakdown["pricing_basis"] = with_openrouter_receipt(
        breakdown["pricing_basis"],
        requested_model_name=requested_model_name,
        observed_model_name=observed_model_name,
        result=result,
        usage=usage,
        receipt=provider_reported_cost,
    )
    return breakdown


def _base_token_charges(
    *,
    rate_card: ProviderRateCard,
    operation: str,
    priced_model: str,
    model_name: str,
    base_dimensions: Mapping[str, str],
    input_tokens: int,
    output_tokens: int,
    cached_tokens: int,
    cache_write_tokens: int,
) -> list[ExecutionCharge]:
    """Price input/output/cached-read tokens, bounding an unpublished cached-read rate at its ceiling."""
    charges: list[ExecutionCharge] = []
    base_quantities = {
        "input_tokens": Decimal(input_tokens),
        "output_tokens": Decimal(output_tokens),
        "cached_input_tokens": Decimal(cached_tokens),
    }
    if not any(base_quantities.values()) and cache_write_tokens:
        return charges
    try:
        base_charge = price_provider_rate_card(
            rate_card=rate_card,
            model=priced_model,
            operation=operation,
            request_dimensions=base_dimensions,
            meter_quantities=base_quantities,
        )
    except ProviderRateCardMissingEntryError as exc:
        # The card publishes no cached-read rate. Price the tokens at their
        # ceiling rather than failing a call the provider was already paid
        # for; input/output have no ceiling and still fail closed.
        if not cached_tokens:
            raise ModelPricingMissingError(model_name) from exc
        priced_quantities = {key: value for key, value in base_quantities.items() if key != "cached_input_tokens"}
        try:
            if any(priced_quantities.values()):
                charges.append(
                    price_provider_rate_card(
                        rate_card=rate_card,
                        model=priced_model,
                        operation=operation,
                        request_dimensions=base_dimensions,
                        meter_quantities=priced_quantities,
                    )
                )
            charges.append(
                _ceiling_cache_charge(
                    rate_card=rate_card,
                    model=priced_model,
                    operation=operation,
                    request_dimensions=base_dimensions,
                    input_dimensions=base_dimensions,
                    bucket="cached",
                    meter="cached_input_tokens",
                    quantity=cached_tokens,
                )
            )
        except ProviderRateCardMissingEntryError as inner:
            raise ModelPricingMissingError(model_name) from inner
        except ProviderRateCardPricingError as inner:
            raise LLMUsageAccountingError(str(inner)) from inner
    except ProviderRateCardPricingError as exc:
        raise LLMUsageAccountingError(str(exc)) from exc
    else:
        charges.append(base_charge)
    return charges


def _cache_write_charge(
    *,
    rate_card: ProviderRateCard,
    operation: str,
    priced_model: str,
    model_name: str,
    request_dimensions: Mapping[str, str],
    input_dimensions: Mapping[str, str],
    quantity: int,
) -> ExecutionCharge:
    """Price one cache-write TTL bucket, bounding an unpublished rate at its ceiling."""
    try:
        return price_provider_rate_card(
            rate_card=rate_card,
            model=priced_model,
            operation=operation,
            request_dimensions=request_dimensions,
            meter_quantities={"cache_write_input_tokens": Decimal(quantity)},
        )
    except ProviderRateCardMissingEntryError:
        # No published cache-creation rate for this route or TTL. Bound it.
        try:
            return _ceiling_cache_charge(
                rate_card=rate_card,
                model=priced_model,
                operation=operation,
                request_dimensions=request_dimensions,
                input_dimensions=input_dimensions,
                bucket="cache_write",
                meter="cache_write_input_tokens",
                quantity=quantity,
            )
        except ProviderRateCardMissingEntryError as inner:
            raise ModelPricingMissingError(model_name) from inner
        except ProviderRateCardPricingError as inner:
            raise LLMUsageAccountingError(str(inner)) from inner
    except ProviderRateCardPricingError as exc:
        raise LLMUsageAccountingError(str(exc)) from exc


def _rate_card_breakdown(
    charges: list[ExecutionCharge],
    *,
    rate_card: ProviderRateCard,
    provider: str,
    priced_model: str,
    service_tier: str | None,
    cache_write_5m_tokens: int,
    cache_write_1h_tokens: int,
) -> CostBreakdown:
    # One bounded line makes the whole charge a bound: the source travels with
    # the charge and its digest so settlement can never present it as exact.
    priced_at_ceiling = any(partial.source == "estimated_ceiling" for partial in charges)
    charge = ExecutionCharge(
        source="estimated_ceiling" if priced_at_ceiling else "rate_card",
        source_reference=rate_card.rate_card_id,
        lines=tuple(line for partial in charges for line in partial.lines),
        total=sum((partial.total for partial in charges), Decimal(0)),
    )

    def meter_total(meter: str) -> Decimal:
        return sum((line.amount for line in charge.lines if line.meter == meter), Decimal(0))

    return {
        "input_cost_usd": meter_total("input_tokens"),
        "output_cost_usd": meter_total("output_tokens"),
        "cached_cost_usd": meter_total("cached_input_tokens"),
        "cache_write_cost_usd": meter_total("cache_write_input_tokens"),
        "total_cost_usd": charge.total,
        "pricing_version": rate_card.source_version,
        "pricing_basis": {
            "model_name": priced_model,
            "provider": provider,
            "service_tier": service_tier or "default",
            "cache_write_5m_tokens": cache_write_5m_tokens,
            "cache_write_1h_tokens": cache_write_1h_tokens,
            "pricing_version": rate_card.source_version,
            "pricing_source": "provider_rate_card",
            "rate_card_id": rate_card.rate_card_id,
            "rate_card_source": rate_card.source,
            "rate_card_digest": rate_card.digest,
            "cost_source": "estimated_ceiling" if priced_at_ceiling else "published_rate",
        },
        "execution_charge": charge,
    }


def cost_breakdown_for_exact_model(
    *,
    model_name: str,
    requested_model_name: str,
    input_tokens: int,
    output_tokens: int,
    cached_tokens: int,
    cache_write_tokens: int,
    service_tier: str | None,
    cache_write_5m_tokens: int = 0,
    cache_write_1h_tokens: int = 0,
    cache_write_ttl_breakdown_present: bool = False,
    result: Any | None = None,
    usage: Any | None = None,
    receipt: ProviderCostReceipt | None = None,
    charge_plan: ProviderChargePlan | None = None,
) -> tuple[CostBreakdown | None, bool]:
    """Compute exact spend for the provider-reported billable model.

    Unknown served variants fail closed. Charging the requested model would
    invent a price-equivalence contract the provider did not supply.
    """
    try:
        provider_reported_cost = receipt or provider_cost_receipt(
            requested_model_name=requested_model_name, result=result, usage=usage
        )
    except InvalidProviderCostReceiptError as exc:
        raise ProviderCostReceiptMissingError(requested_model_name) from exc
    provider = provider_for_model(requested_model_name) or "provider"
    if requires_exact_provider_cost_receipt(requested_model_name) and (
        charge_plan is None or charge_plan.rate_card is None
    ):
        if provider_reported_cost is None:
            logger.error(
                f"{provider} omitted the exact cost receipt for requested model '{requested_model_name}'",
                event="llm.cost_computation.provider_receipt_missing",
                data={"model": requested_model_name, "observed_model": model_name},
            )
            raise ProviderCostReceiptMissingError(requested_model_name)
        return (
            _provider_receipt_breakdown(
                provider_reported_cost,
                provider=provider,
                requested_model_name=requested_model_name,
                observed_model_name=model_name,
                service_tier=service_tier,
                result=result,
                usage=usage,
            ),
            False,
        )

    if charge_plan is None or charge_plan.rate_card is None:
        raise ModelPricingMissingError(model_name)

    priced_model = rate_card_accounting_model_name(
        model_name,
        charge_plan=charge_plan,
    )
    billable_input_tokens = input_tokens + cached_tokens + cache_write_tokens
    try:
        cache_write_quantities = _cache_write_quantities_for_pricing(
            priced_model,
            cache_write_tokens=cache_write_tokens,
            cache_write_5m_tokens=cache_write_5m_tokens,
            cache_write_1h_tokens=cache_write_1h_tokens,
            ttl_breakdown_present=cache_write_ttl_breakdown_present,
            requested_ttl=charge_plan.requested_cache_write_ttl,
        )
    except ValueError as exc:
        raise LLMUsageAccountingError(str(exc)) from exc

    base_dimensions = captured_rate_card_dimensions(
        charge_plan=charge_plan,
        model=priced_model,
        service_tier=service_tier,
        billable_input_tokens=billable_input_tokens,
        cache_write_tokens=0,
        cache_write_ttl=None,
    )
    charges = _base_token_charges(
        rate_card=charge_plan.rate_card,
        operation=charge_plan.operation,
        priced_model=priced_model,
        model_name=model_name,
        base_dimensions=base_dimensions,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cached_tokens=cached_tokens,
        cache_write_tokens=cache_write_tokens,
    )
    for cache_ttl, quantity in cache_write_quantities.items():
        if not quantity:
            continue
        charges.append(
            _cache_write_charge(
                rate_card=charge_plan.rate_card,
                operation=charge_plan.operation,
                priced_model=priced_model,
                model_name=model_name,
                request_dimensions=captured_rate_card_dimensions(
                    charge_plan=charge_plan,
                    model=priced_model,
                    service_tier=service_tier,
                    billable_input_tokens=billable_input_tokens,
                    cache_write_tokens=quantity,
                    cache_write_ttl=cache_ttl,
                ),
                input_dimensions=base_dimensions,
                quantity=quantity,
            )
        )
    breakdown = _rate_card_breakdown(
        charges,
        rate_card=charge_plan.rate_card,
        provider=charge_plan.provider,
        priced_model=priced_model,
        service_tier=service_tier,
        cache_write_5m_tokens=cache_write_5m_tokens,
        cache_write_1h_tokens=cache_write_1h_tokens,
    )
    return breakdown, False


def _card_priced_ceiling(
    *,
    requested_model_name: str,
    charge_plan: ProviderChargePlan,
    input_tokens: int,
    output_tokens: int,
    cached_tokens: int,
    cache_write_tokens: int,
    service_tier: str | None,
    cache_write_5m_tokens: int,
    cache_write_1h_tokens: int,
    cache_write_ttl_breakdown_present: bool,
) -> CostBreakdown | None:
    """Price the observed tokens against the pre-dispatch card entry."""
    try:
        breakdown, _ = cost_breakdown_for_exact_model(
            model_name=requested_model_name,
            requested_model_name=requested_model_name,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_tokens=cached_tokens,
            cache_write_tokens=cache_write_tokens,
            service_tier=service_tier,
            cache_write_5m_tokens=cache_write_5m_tokens,
            cache_write_1h_tokens=cache_write_1h_tokens,
            cache_write_ttl_breakdown_present=cache_write_ttl_breakdown_present,
            charge_plan=charge_plan,
        )
    except LLMUsageAccountingError:
        # Even the pre-dispatch entry cannot price this shape, so there is
        # no ceiling to record.
        return None
    return breakdown


def estimated_ceiling_breakdown(
    *,
    requested_model_name: str,
    charge_plan: ProviderChargePlan | None,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cached_tokens: int = 0,
    cache_write_tokens: int = 0,
    service_tier: str | None = None,
    cache_write_5m_tokens: int = 0,
    cache_write_1h_tokens: int = 0,
    cache_write_ttl_breakdown_present: bool = False,
) -> CostBreakdown | None:
    """Bound spend the provider already took but would not price exactly.

    The basis is the captured rate card, priced for the observed tokens
    against the REQUESTED model — the entry validated before dispatch. A
    served snapshot id the card has never seen carries no price of its own,
    and the requested entry is the schedule the tenant actually agreed to.

    Returns ``None`` when the request captured no card (receipt-authoritative
    providers) or the card cannot price the shape — the caller then has
    nothing to record and its original error stands.
    """
    if charge_plan is not None and charge_plan.rate_card is not None:
        breakdown = _card_priced_ceiling(
            requested_model_name=requested_model_name,
            charge_plan=charge_plan,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_tokens=cached_tokens,
            cache_write_tokens=cache_write_tokens,
            service_tier=service_tier,
            cache_write_5m_tokens=cache_write_5m_tokens,
            cache_write_1h_tokens=cache_write_1h_tokens,
            cache_write_ttl_breakdown_present=cache_write_ttl_breakdown_present,
        )
        if breakdown is not None:
            breakdown["execution_charge"] = as_estimated_ceiling(breakdown["execution_charge"])
            breakdown["pricing_basis"] = {
                **breakdown["pricing_basis"],
                "cost_source": "estimated_ceiling",
                "ceiling_basis": "captured_rate_card",
                "ceiling_priced_model": requested_model_name,
            }
            return breakdown

    return None


def charge_allocates_across_meters(charge: ExecutionCharge | None, rate_card_id: str | None) -> bool:
    """True when the charge's component costs must sum to its total.

    Mirrors the durable envelope: exact card prices always allocate, a
    ceiling allocates only when it was priced from a card, and a request-total
    charge never does.
    """
    if charge is None:
        return False
    return charge.source == "rate_card" or (charge.source == "estimated_ceiling" and rate_card_id is not None)


def charge_rate_card_id(charge: ExecutionCharge | None, charge_plan: ProviderChargePlan | None) -> str | None:
    """Name the captured card only when the charge was actually priced from it.

    A receipt-priced charge is not a card price even on a request that
    captured one, and the durable envelope rejects a charge that claims a card
    its source_reference does not name.
    """
    if charge is None or charge_plan is None or charge_plan.rate_card_id is None:
        return None
    return charge_plan.rate_card_id if charge.source_reference == charge_plan.rate_card_id else None


def priced_execution_breakdown(
    *,
    requested_model: str,
    charge_plan: ProviderChargePlan | None,
    tenant_id: str | None,
    operation: str,
    result: Any | None,
    usage: Any,
    tokens: TokenUsage,
    requested_service_tier: str | None,
    receipt: ProviderCostReceipt | None = None,
) -> tuple[CostBreakdown, str, str | None]:
    """Price one already-paid provider execution, or bound it with a flagged ceiling.

    Exact pricing wins when the receipt or the captured card can supply it. An
    ``estimated_ceiling`` marks the dispatch outcome unknown and preserves its
    hold. Reconciliation may later settle the hold as an explicitly estimated
    charge. An execution without a ceiling basis raises.

    Returns the breakdown, the model id to record as served, and the effective service tier.
    """
    observed_model = response_model_name(result, requested_model) if result is not None else requested_model
    reported_tier = read_provider_service_tier(result)
    service_tier = service_tier_for_exact_accounting(
        model=requested_model,
        charge_plan=charge_plan,
        requested_service_tier=requested_service_tier,
        provider_reported_service_tier=reported_tier,
    )
    try:
        receipt = receipt or provider_cost_receipt_or_none(
            requested_model_name=requested_model,
            result=result,
            usage=usage,
        )
        require_rate_card_provider_usage(model=requested_model, usage=usage, charge_plan=charge_plan, receipt=receipt)
        accounting_model = rate_card_accounting_model_name(observed_model, charge_plan=charge_plan)
        breakdown, _ = cost_breakdown_for_exact_model(
            model_name=accounting_model,
            requested_model_name=requested_model,
            input_tokens=max(0, tokens.input_tokens - tokens.cache_read_tokens - tokens.cache_creation_tokens),
            output_tokens=tokens.output_tokens,
            cached_tokens=tokens.cache_read_tokens,
            cache_write_tokens=tokens.cache_creation_tokens,
            service_tier=service_tier,
            cache_write_5m_tokens=tokens.cache_write_5m_tokens,
            cache_write_1h_tokens=tokens.cache_write_1h_tokens,
            cache_write_ttl_breakdown_present=tokens.cache_write_ttl_breakdown_present,
            result=result,
            usage=usage,
            receipt=receipt,
            charge_plan=charge_plan,
        )
        if breakdown is None:
            raise ModelPricingMissingError(accounting_model)
    except (ModelPricingMissingError, ProviderCostReceiptMissingError) as pricing_exc:
        require_rate_card_provider_usage(model=requested_model, usage=usage, charge_plan=charge_plan, receipt=receipt)
        receipt = None
        accounting_model = observed_model
        ceiling = estimated_ceiling_breakdown(
            requested_model_name=requested_model,
            charge_plan=charge_plan,
            input_tokens=max(0, tokens.input_tokens - tokens.cache_read_tokens - tokens.cache_creation_tokens),
            output_tokens=tokens.output_tokens,
            cached_tokens=tokens.cache_read_tokens,
            cache_write_tokens=tokens.cache_creation_tokens,
            service_tier=service_tier,
            cache_write_5m_tokens=tokens.cache_write_5m_tokens,
            cache_write_1h_tokens=tokens.cache_write_1h_tokens,
            cache_write_ttl_breakdown_present=tokens.cache_write_ttl_breakdown_present,
        )
        breakdown = apply_estimated_ceiling(
            ceiling,
            exc=pricing_exc,
            model=requested_model,
            tenant_id=tenant_id,
            operation=operation,
        )
    breakdown["pricing_basis"] = pricing_basis_for_usage(
        breakdown["pricing_basis"],
        requested_service_tier=requested_service_tier,
        actual_service_tier=service_tier,
        provider_reported_service_tier=reported_tier,
        requested_model_name=requested_model,
        observed_model_name=accounting_model,
        result=result,
        usage=usage,
        receipt=receipt,
    )
    return breakdown, accounting_model, service_tier


def apply_estimated_ceiling(
    breakdown: CostBreakdown | None,
    *,
    exc: ModelPricingMissingError | ProviderCostReceiptMissingError,
    model: str,
    tenant_id: str | None,
    operation: str,
) -> CostBreakdown:
    """Log the degradation and hand back the ceiling; without one the charge is unknown.

    Every caller has already dispatched, so a missing price here is never the
    pre-dispatch refusal ``ModelPricingMissingError`` describes.
    """
    if breakdown is None:
        if isinstance(exc, ProviderChargeUnknownError):
            raise exc
        raise ProviderChargeUnknownError(
            model, f"Provider served {model!r} but AgentFlow has no price for it; spend was not recorded"
        ) from exc
    logger.warning(
        f"Provider was paid for '{model}' but would not price the request exactly; "
        f"bounding it at an unsettled estimated ceiling of {canonical_decimal(breakdown['total_cost_usd'])} USD",
        event="llm.cost_computation.estimated_ceiling_recorded",
        data={
            "model": model,
            "tenant_id": tenant_id,
            "operation": operation,
            "error_type": type(exc).__name__,
            "ceiling_basis": breakdown["pricing_basis"].get("ceiling_basis"),
            "ceiling_usd": canonical_decimal(breakdown["total_cost_usd"]),
        },
    )
    return breakdown
