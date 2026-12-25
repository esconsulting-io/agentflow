"""Settle raw provider receipts through canonical billing and durable usage recording."""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
import json
from typing import Any

from agentflow_core.budget.provider_dispatch_attempt import (
    ProviderDispatchAttempt,
    record_provider_dispatch_unknown,
)
from agentflow_core.llm.billing import usage_recording
from agentflow_core.llm.billing.errors import (
    LLMUsageAccountingError,
    ModelPricingMissingError,
    ProviderCostReceiptMissingError,
)
from agentflow_core.llm.billing.pricing import (
    CostBreakdown,
    get_pricing_version,
)
from agentflow_core.llm.billing.provider_charge_plan import ProviderChargePlan
from agentflow_core.llm.billing.provider_rate_cards import (
    price_provider_rate_card,
)
from agentflow_core.llm.billing.provider_receipts import (
    ProviderCostReceipt,
    requires_exact_provider_cost_receipt,
)
from agentflow_core.llm.billing.provider_usage_pricing import (
    apply_estimated_ceiling,
    captured_rate_card_dimensions,
    charge_allocates_across_meters,
    charge_rate_card_id,
    cost_breakdown_for_exact_model,
    estimated_ceiling_breakdown,
    priced_execution_breakdown,
    provider_cost_receipt_or_none,
    rate_card_accounting_model_name,
    response_model_name,
)
from agentflow_core.llm.model_registry import (
    get_canonical_model_id,
)
from agentflow_core.llm.usage_helpers import (
    LiteLLMUnitPricing,
    TokenUsage,
    embedding_input_pricing,
    usage_field,
    usage_int,
)
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import redact_value
from agentflow_core.usage_contracts.execution_charges import (
    BillableLineItem,
    ExecutionCharge,
)
from agentflow_core.utils.async_tasks import await_cancellation_safe

logger = get_logger()


def redacted_provider_usage(value: Any) -> Any | None:
    """Return a JSON-safe copy of a provider usage payload for diagnostics."""
    if value is None:
        return None

    redacted = redact_value(value, max_depth=8, max_items=50, max_string=2000)
    try:
        return json.loads(json.dumps(redacted, default=str))
    except (TypeError, ValueError):
        return None


def provider_usage_metadata(value: Any) -> dict[str, Any]:
    usage = redacted_provider_usage(value)
    return {"provider_usage": usage} if usage is not None else {}


def response_identity_metadata(response: Any) -> dict[str, str]:
    """Keep observed response identity separate from canonical billing model names."""
    metadata: dict[str, str] = {}
    for response_field in ("model", "id"):
        value = usage_field(response, response_field)
        if isinstance(value, str) and value:
            metadata[f"provider_response_{response_field}"] = value
    return metadata


async def record_raw_chat_completion_usage(
    *,
    tenant_id: str | None,
    context: Any | None,
    model: str,
    response: Any,
    duration_ms: int,
    usage_event_key: str | None = None,
    provider_dispatch_attempt: ProviderDispatchAttempt | None = None,
    charge_plan: ProviderChargePlan | None = None,
    success: bool = True,
    error_type: str | None = None,
    operation: str = "chat_completion",
    requested_model_name: str | None = None,
    resolved_model_name: str | None = None,
    requested_service_tier: str | None = None,
    metadata: Mapping[str, Any] | None = None,
    original_error: BaseException | None = None,
) -> tuple[TokenUsage, CostBreakdown, str, str | None]:
    """Settle one completed chat/Responses receipt through the same financial handoff.

    A completed response is accepted-spend evidence even when its public output
    fails validation. Accounting failure retains its hold, never a zero charge;
    an original protocol/cancellation error remains primary when supplied.
    """
    try:
        if tenant_id is not None and charge_plan is None:
            raise LLMUsageAccountingError("Successful raw chat usage requires a captured provider charge plan")
        usage = usage_field(response, "usage")
        tokens = TokenUsage.from_provider(usage, responses=operation == "responses_api")
        breakdown, cost_model, actual_service_tier = priced_execution_breakdown(
            requested_model=model,
            charge_plan=charge_plan,
            tenant_id=tenant_id,
            operation=operation,
            result=response,
            usage=usage,
            tokens=tokens,
            requested_service_tier=requested_service_tier,
        )
        recorded = await usage_recording.record_llm_usage_event(
            tenant_id=tenant_id,
            context=context,
            model=cost_model,
            input_tokens=tokens.input_tokens,
            output_tokens=tokens.output_tokens,
            cached_tokens=tokens.cache_read_tokens,
            cache_write_tokens=tokens.cache_creation_tokens,
            reasoning_tokens=tokens.reasoning_tokens,
            input_cost_usd=breakdown["input_cost_usd"],
            output_cost_usd=breakdown["output_cost_usd"],
            cached_cost_usd=breakdown["cached_cost_usd"],
            cache_write_cost_usd=breakdown["cache_write_cost_usd"],
            total_cost_usd=breakdown["total_cost_usd"],
            pricing_version=breakdown["pricing_version"],
            pricing_basis=breakdown["pricing_basis"],
            usage_event_key=usage_event_key,
            duration_ms=duration_ms,
            success=success,
            error_type=error_type,
            metadata={
                **(metadata if metadata is not None else {}),
                "operation": operation,
                "stream": False,
                **provider_usage_metadata(usage),
                **response_identity_metadata(response),
            },
            provider_dispatch_attempt=provider_dispatch_attempt,
            execution_charge=breakdown["execution_charge"],
            installation_id=charge_plan.installation_id if charge_plan is not None else None,
            billing_scope_id=charge_plan.billing_scope_id if charge_plan is not None else None,
            credential_version_id=charge_plan.credential_version_id if charge_plan is not None else None,
            rate_card_id=charge_rate_card_id(breakdown["execution_charge"], charge_plan),
            billing_provider=charge_plan.provider if charge_plan is not None else None,
            requested_model_name=requested_model_name or model,
            resolved_model_name=resolved_model_name or model,
            served_model_name=cost_model,
        )
        charge = breakdown["execution_charge"]
        estimated = charge is not None and charge.source == "estimated_ceiling"
        if tenant_id and not recorded and not estimated:
            raise LLMUsageAccountingError("Billable raw chat usage could not be durably recorded")
        return tokens, breakdown, cost_model, actual_service_tier

    except BaseException as accounting_error:
        if provider_dispatch_attempt is not None:
            try:
                await await_cancellation_safe(
                    record_provider_dispatch_unknown(provider_dispatch_attempt, reason=type(accounting_error).__name__)
                )
            except Exception as evidence_error:  # noqa: BLE001 - keep terminal evidence and primary failure intact
                logger.error(
                    "Could not retain completed provider accounting failure",
                    event="llm.cost_accounting.completed_receipt_unknown_failed",
                    data={"usage_event_key": usage_event_key, "error_type": type(evidence_error).__name__},
                    exc_info=True,
                )
        if original_error is not None:
            raise original_error from accounting_error
        raise


def _embedding_charge(
    *,
    ceiling: CostBreakdown | None,
    exact_receipt: ProviderCostReceipt | None,
    pricing: LiteLLMUnitPricing | None,
    charge_plan: ProviderChargePlan | None,
    model: str,
    accounting_model: str,
    input_tokens: int,
    response: Any,
    usage: Any,
) -> tuple[Decimal, str, dict[str, Any], ExecutionCharge | None, str | None]:
    """Price an embedding: ceiling, then provider receipt, then captured rate card, then code catalog rate."""
    rate = pricing["rate"] if pricing is not None else None
    cost = Decimal(input_tokens) * rate if rate is not None and input_tokens > 0 else Decimal(0)
    pricing_version = pricing["pricing_version"] if pricing is not None else get_pricing_version()
    pricing_basis: dict[str, Any]
    execution_charge: ExecutionCharge | None = None
    rate_card_id: str | None = None
    if ceiling is not None:
        cost = ceiling["total_cost_usd"]
        pricing_version = ceiling["pricing_version"]
        pricing_basis = {**ceiling["pricing_basis"], "billable_units": input_tokens, "operation": "embedding"}
        execution_charge = ceiling["execution_charge"]
        rate_card_id = charge_rate_card_id(execution_charge, charge_plan)
    elif exact_receipt is not None:
        breakdown, _ = cost_breakdown_for_exact_model(
            model_name=accounting_model,
            requested_model_name=model,
            input_tokens=input_tokens,
            output_tokens=0,
            cached_tokens=0,
            cache_write_tokens=0,
            service_tier=None,
            result=response,
            usage=usage,
            receipt=exact_receipt,
            charge_plan=charge_plan,
        )
        if breakdown is None:
            raise ModelPricingMissingError(model)
        cost = breakdown["total_cost_usd"]
        pricing_version = breakdown["pricing_version"]
        pricing_basis = {**breakdown["pricing_basis"], "billable_units": input_tokens, "operation": "embedding"}
        execution_charge = breakdown["execution_charge"]
    elif charge_plan is not None and charge_plan.rate_card is not None:
        execution_charge = price_provider_rate_card(
            rate_card=charge_plan.rate_card,
            model=accounting_model,
            operation=charge_plan.operation,
            request_dimensions=captured_rate_card_dimensions(
                charge_plan=charge_plan,
                model=accounting_model,
                service_tier=None,
                billable_input_tokens=input_tokens,
                cache_write_tokens=0,
                cache_write_ttl=None,
            ),
            meter_quantities={"input_tokens": Decimal(input_tokens)},
        )
        cost = execution_charge.total
        pricing_version = charge_plan.rate_card.source_version
        rate_card_id = charge_plan.rate_card.rate_card_id
        pricing_basis = {
            "pricing_source": "provider_rate_card",
            "rate_card_id": rate_card_id,
            "rate_card_source": charge_plan.rate_card.source,
            "rate_card_digest": charge_plan.rate_card.digest,
            "billable_units": input_tokens,
            "operation": "embedding",
        }
    elif pricing is not None:
        rate = pricing["rate"]
        pricing_basis = {
            **pricing,
            "rate": str(rate),
            "billable_units": input_tokens,
            "operation": "embedding",
        }
        execution_charge = ExecutionCharge(
            source="rate_card",
            source_reference=pricing_version,
            lines=(
                BillableLineItem(
                    meter="input_tokens",
                    quantity=Decimal(input_tokens),
                    unit="token",
                    unit_size=Decimal(1),
                    unit_price=rate,
                    amount=cost,
                    dimensions={
                        "model": get_canonical_model_id(accounting_model) or accounting_model,
                        "operation": "embedding",
                    },
                ),
            ),
            total=cost,
        )
    else:
        pricing_basis = {"pricing_source": "missing", "operation": "embedding"}
    return cost, pricing_version, pricing_basis, execution_charge, rate_card_id


async def record_raw_embedding_usage(
    *,
    tenant_id: str | None,
    context: Any | None,
    model: str,
    response: Any,
    duration_ms: int,
    usage_event_key: str | None = None,
    provider_dispatch_attempt: ProviderDispatchAttempt | None = None,
    charge_plan: ProviderChargePlan | None = None,
    metadata: dict[str, Any] | None = None,
    requested_model_name: str | None = None,
    resolved_model_name: str | None = None,
) -> None:
    """Record a usage event for an embedding obtained from a raw
    ``litellm.aembedding`` call that bypasses the embedder pipeline.

    Direct providers use the request-time embedding rate card with Decimal
    arithmetic. Receipt-authoritative providers must return their exact charge
    in the completed response or accounting fails closed."""
    if tenant_id is not None and charge_plan is None:
        raise LLMUsageAccountingError("Successful raw embedding usage requires a captured provider charge plan")
    usage = getattr(response, "usage", None)
    event_metadata = {
        "operation": "embedding",
        **(metadata or {}),
        **provider_usage_metadata(usage),
        **response_identity_metadata(response),
    }
    usage_fields = ("prompt_tokens", "input_tokens", "total_tokens")
    input_tokens = usage_int(usage, *usage_fields)
    requested_model = requested_model_name or model
    resolved_model = resolved_model_name or model
    served_model = response_model_name(response, resolved_model)
    accounting_model = served_model
    ceiling: CostBreakdown | None = None
    exact_receipt: ProviderCostReceipt | None = None
    try:
        exact_receipt = provider_cost_receipt_or_none(requested_model_name=model, result=response, usage=usage)
        if exact_receipt is None and not any(usage_field(usage, field) is not None for field in usage_fields):
            raise LLMUsageAccountingError("Successful embedding response omitted billable token usage")
        if requires_exact_provider_cost_receipt(model) and exact_receipt is None:
            raise ProviderCostReceiptMissingError(model)
        if charge_plan is not None and charge_plan.rate_card is not None:
            accounting_model = rate_card_accounting_model_name(served_model, charge_plan=charge_plan)
    except (ModelPricingMissingError, ProviderCostReceiptMissingError) as pricing_exc:
        # The embedding was produced and billed; only its exact price is
        # unavailable. The flagged bound marks the attempt unknown, never settled.
        exact_receipt = None
        ceiling = apply_estimated_ceiling(
            estimated_ceiling_breakdown(
                requested_model_name=model,
                charge_plan=charge_plan,
                input_tokens=input_tokens,
            ),
            exc=pricing_exc,
            model=model,
            tenant_id=tenant_id,
            operation="embedding",
        )
    pricing = embedding_input_pricing(accounting_model)
    if (
        ceiling is None
        and not requires_exact_provider_cost_receipt(model)
        and input_tokens > 0
        and pricing is None
        and (charge_plan is None or charge_plan.rate_card is None)
    ):
        # Preflight proved the REQUESTED embedding model priceable; the provider
        # served a model id we have no rate for. The embedding was produced and
        # billed, so bound the charge instead of dropping it. The ceiling still
        # re-raises when no basis exists at all.
        ceiling = apply_estimated_ceiling(
            estimated_ceiling_breakdown(
                requested_model_name=model,
                charge_plan=charge_plan,
                input_tokens=input_tokens,
            ),
            exc=ModelPricingMissingError(accounting_model),
            model=accounting_model,
            tenant_id=tenant_id,
            operation="embedding",
        )
    cost, pricing_version, pricing_basis, execution_charge, rate_card_id = _embedding_charge(
        ceiling=ceiling,
        exact_receipt=exact_receipt,
        pricing=pricing,
        charge_plan=charge_plan,
        model=model,
        accounting_model=accounting_model,
        input_tokens=input_tokens,
        response=response,
        usage=usage,
    )

    # A request-total charge (a provider receipt, or a ceiling with no card
    # behind it) allocates nothing across meters.
    component_input_cost = cost if charge_allocates_across_meters(execution_charge, rate_card_id) else Decimal(0)
    recorded = await usage_recording.record_llm_usage_event(
        tenant_id=tenant_id,
        context=context,
        model=accounting_model,
        input_tokens=input_tokens,
        output_tokens=0,
        cached_tokens=0,
        cache_write_tokens=0,
        input_cost_usd=component_input_cost,
        total_cost_usd=cost,
        pricing_version=pricing_version,
        pricing_basis=pricing_basis,
        usage_event_key=usage_event_key,
        duration_ms=duration_ms,
        success=True,
        metadata=event_metadata,
        provider_dispatch_attempt=provider_dispatch_attempt,
        execution_charge=execution_charge,
        installation_id=charge_plan.installation_id if charge_plan is not None else None,
        billing_scope_id=charge_plan.billing_scope_id if charge_plan is not None else None,
        credential_version_id=charge_plan.credential_version_id if charge_plan is not None else None,
        rate_card_id=rate_card_id,
        billing_provider=charge_plan.provider if charge_plan is not None else None,
        requested_model_name=requested_model,
        resolved_model_name=resolved_model,
        served_model_name=accounting_model,
    )
    if tenant_id and not recorded:
        raise LLMUsageAccountingError("Embedding usage could not be durably recorded")
