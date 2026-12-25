"""Pure pricing of terminal provider batches: charge-plan (de)serialization, usage totals and breakdowns."""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from agentflow_core.batch.provider_batches import ProviderBatchError, canonical_provider_batch_model_id
from agentflow_core.llm._prompt_cache import _cache_write_quantities_for_pricing
from agentflow_core.llm.billing.provider_charge_plan import ProviderChargePlan
from agentflow_core.llm.billing.provider_rate_cards import ProviderRateCard, ProviderRateEntry, price_provider_rate_card
from agentflow_core.llm.billing.provider_receipts import (
    InvalidProviderCostReceiptError,
    ProviderCostReceipt,
    xai_batch_cost_receipt,
)
from agentflow_core.llm.billing.provider_usage_pricing import captured_rate_card_dimensions
from agentflow_core.llm.usage_helpers import extract_cache_tokens, extract_reasoning_tokens, usage_int
from agentflow_core.usage_contracts.execution_charges import BillableLineItem, ExecutionCharge

_PROVIDER_BATCH_SERVICE_TIER_PROVIDERS = frozenset({"anthropic", "google", "openai", "xai"})
_PROVIDER_CHARGE_PLAN_METADATA_KEY = "agentflow_execution_charge_plan"


def _serialize_provider_charge_plan(charge_plan: ProviderChargePlan) -> dict[str, Any]:
    rate_card = charge_plan.rate_card
    return {
        "schema": "agentflow.provider_charge_plan.v1",
        "installation_id": charge_plan.installation_id,
        "billing_scope_id": charge_plan.billing_scope_id,
        "credential_version_id": charge_plan.credential_version_id,
        "provider": charge_plan.provider,
        "operation": charge_plan.operation,
        "effective_at": charge_plan.effective_at.astimezone(timezone.utc).isoformat(timespec="microseconds"),
        "request_dimensions": dict(charge_plan.request_dimensions),
        "rate_card": (
            {
                "rate_card_id": rate_card.rate_card_id,
                "digest": rate_card.digest,
                **rate_card.canonical_payload(),
            }
            if rate_card is not None
            else None
        ),
    }


def deserialize_provider_charge_plan(provider_metadata: dict[str, Any]) -> ProviderChargePlan:
    payload = provider_metadata.get(_PROVIDER_CHARGE_PLAN_METADATA_KEY)
    if payload is None and isinstance(provider_metadata.get("submission"), dict):
        payload = provider_metadata["submission"].get(_PROVIDER_CHARGE_PLAN_METADATA_KEY)
    if not isinstance(payload, dict) or payload.get("schema") != "agentflow.provider_charge_plan.v1":
        raise ProviderBatchError("Provider batch is missing its request-time execution charge plan")

    def required_string(name: str) -> str:
        value = payload.get(name)
        if type(value) is not str or not value or value != value.strip():
            raise ProviderBatchError(f"Provider batch execution charge plan has invalid {name}")
        return value

    try:
        effective_at = datetime.fromisoformat(required_string("effective_at"))
    except ValueError as exc:
        raise ProviderBatchError("Provider batch execution charge plan has invalid effective_at") from exc
    if effective_at.tzinfo is None or effective_at.utcoffset() is None:
        raise ProviderBatchError("Provider batch execution charge plan effective_at must be timezone-aware")
    request_dimensions = payload.get("request_dimensions")
    if not isinstance(request_dimensions, dict) or any(
        type(key) is not str or type(value) is not str or not key or not value
        for key, value in request_dimensions.items()
    ):
        raise ProviderBatchError("Provider batch execution charge plan has invalid request_dimensions")

    rate_card_payload = payload.get("rate_card")
    rate_card: ProviderRateCard | None = None
    if rate_card_payload is not None:
        if (
            not isinstance(rate_card_payload, dict)
            or rate_card_payload.get("schema") != "agentflow.provider_rate_card.v1"
        ):
            raise ProviderBatchError("Provider batch execution charge plan has an invalid rate card")
        raw_entries = rate_card_payload.get("entries")
        if not isinstance(raw_entries, list):
            raise ProviderBatchError("Provider batch execution charge plan rate card has invalid entries")
        try:
            entries = tuple(
                ProviderRateEntry(
                    model=entry["model"],
                    operation=entry["operation"],
                    meter=entry["meter"],
                    unit=entry["unit"],
                    unit_size=Decimal(entry["unit_size"]),
                    unit_price=Decimal(entry["unit_price"]),
                    dimensions=entry["dimensions"],
                )
                for entry in raw_entries
                if isinstance(entry, dict)
            )
            if len(entries) != len(raw_entries):
                raise ValueError("invalid rate entry")
            rate_card = ProviderRateCard(
                rate_card_id=rate_card_payload["rate_card_id"],
                billing_scope_id=rate_card_payload.get("billing_scope_id"),
                provider=rate_card_payload["provider"],
                source=rate_card_payload["source"],
                source_version=rate_card_payload["source_version"],
                currency=rate_card_payload["currency"],
                effective_from=datetime.fromisoformat(rate_card_payload["effective_from"]),
                entries=entries,
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ProviderBatchError("Provider batch execution charge plan has a malformed rate card") from exc
        if rate_card.digest != rate_card_payload.get("digest"):
            raise ProviderBatchError("Provider batch execution charge plan rate card digest does not match")

    charge_plan = ProviderChargePlan(
        installation_id=required_string("installation_id") if payload.get("installation_id") is not None else None,
        billing_scope_id=required_string("billing_scope_id"),
        credential_version_id=required_string("credential_version_id"),
        provider=required_string("provider"),
        operation=required_string("operation"),
        effective_at=effective_at,
        request_dimensions=request_dimensions,
        rate_card=rate_card,
    )
    if rate_card is not None and (
        rate_card.provider != charge_plan.provider
        or rate_card.billing_scope_id not in {None, charge_plan.billing_scope_id}
    ):
        raise ProviderBatchError("Provider batch execution charge plan rate card identity does not match")
    return charge_plan


def _provider_batch_usage_items(
    provider_metadata: dict[str, Any],
    item_results: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], str]:
    usage_items = []
    for result in item_results:
        if not isinstance(result, dict):
            continue
        usage = result.get("usage")
        if isinstance(usage, dict):
            usage_items.append(
                {
                    "usage": usage,
                    "provider_model": result.get("provider_model"),
                }
            )
    if usage_items:
        return usage_items, "item_results"
    if isinstance(provider_metadata.get("usage"), dict):
        usage_item = {"usage": provider_metadata["usage"], "provider_model": provider_metadata.get("provider_model")}
        return [usage_item], "provider_metadata"
    return [], "missing"


def _batch_usage_tokens(usage: dict[str, Any]) -> dict[str, int]:
    cache_usage = extract_cache_tokens(usage)
    cache_read = cache_usage.cache_read_tokens
    cache_create = cache_usage.cache_creation_tokens
    return {
        "input_tokens": usage_int(usage, "prompt_tokens", "input_tokens"),
        "output_tokens": usage_int(usage, "completion_tokens", "output_tokens"),
        "cached_tokens": cache_read,
        "cache_write_tokens": cache_create,
        "cache_write_5m_tokens": cache_usage.cache_write_5m_tokens,
        "cache_write_1h_tokens": cache_usage.cache_write_1h_tokens,
        "cache_write_ttl_breakdown_present": int(cache_usage.ttl_breakdown_present),
        "reasoning_tokens": extract_reasoning_tokens(usage),
    }


def _provider_batch_usage_totals(usage_items: list[dict[str, Any]]) -> dict[str, int] | None:
    totals = {
        "input_tokens": 0,
        "output_tokens": 0,
        "cached_tokens": 0,
        "cache_write_tokens": 0,
        "reasoning_tokens": 0,
    }
    for item in usage_items:
        usage = item["usage"]
        usage_tokens = _batch_usage_tokens(usage)
        for key in totals:
            totals[key] += usage_tokens[key]
    return totals if usage_items else None


def _provider_batch_service_tier(provider: str) -> str | None:
    return "batch" if provider in _PROVIDER_BATCH_SERVICE_TIER_PROVIDERS else None


def _provider_batch_item_model(
    item: dict[str, Any],
    *,
    fallback_model: str,
    provider: str,
    allowed_models: Collection[str],
) -> tuple[str, str | None]:
    provider_model = item.get("provider_model")
    if provider_model is None:
        return fallback_model, None
    return (
        canonical_provider_batch_model_id(
            provider_model,
            provider=provider,
            allowed_models=allowed_models,
        ),
        provider_model if isinstance(provider_model, str) else None,
    )


def _provider_reported_batch_cost_usd(
    provider: str,
    provider_metadata: dict[str, Any],
    item_results: list[dict[str, Any]],
) -> ProviderCostReceipt | None:
    if provider != "xai":
        return None
    try:
        return xai_batch_cost_receipt(provider_metadata, item_results)
    except InvalidProviderCostReceiptError as exc:
        raise ProviderBatchError(str(exc)) from exc


def _provider_batch_rate_card_breakdown(
    *,
    charge_plan: ProviderChargePlan,
    requested_model: str,
    resolved_model: str | None = None,
    usage_items: list[dict[str, Any]],
) -> dict[str, Any]:
    rate_card = charge_plan.rate_card
    if rate_card is None:
        raise ProviderBatchError("Provider batch rate-card pricing requires a captured rate card")
    charges: list[ExecutionCharge] = []
    provider_models: set[str] = set()
    provider_reported_models: set[str] = set()
    available_models = rate_card.models_for_operation(charge_plan.operation)
    resolved_model = resolved_model or requested_model
    for item in usage_items:
        model, provider_reported_model = _provider_batch_item_model(
            item,
            fallback_model=resolved_model,
            provider=charge_plan.provider,
            allowed_models=available_models,
        )
        provider_models.add(model)
        if provider_reported_model is not None:
            provider_reported_models.add(provider_reported_model)
        if model not in available_models:
            raise ProviderBatchError(
                f"Provider batch returned model {model!r}, which is absent from captured rate card "
                f"{rate_card.rate_card_id!r}"
            )
        usage_tokens = _batch_usage_tokens(item["usage"])
        non_cached_input = max(
            0,
            usage_tokens["input_tokens"] - usage_tokens["cached_tokens"] - usage_tokens["cache_write_tokens"],
        )
        try:
            cache_write_quantities = _cache_write_quantities_for_pricing(
                model,
                cache_write_tokens=usage_tokens["cache_write_tokens"],
                cache_write_5m_tokens=usage_tokens["cache_write_5m_tokens"],
                cache_write_1h_tokens=usage_tokens["cache_write_1h_tokens"],
                ttl_breakdown_present=bool(usage_tokens["cache_write_ttl_breakdown_present"]),
                requested_ttl=charge_plan.requested_cache_write_ttl,
            )
        except ValueError as exc:
            raise ProviderBatchError(str(exc)) from exc
        base_quantities = {
            "input_tokens": Decimal(non_cached_input),
            "output_tokens": Decimal(usage_tokens["output_tokens"]),
            "cached_input_tokens": Decimal(usage_tokens["cached_tokens"]),
        }
        if any(base_quantities.values()) or not usage_tokens["cache_write_tokens"]:
            charges.append(
                price_provider_rate_card(
                    rate_card=rate_card,
                    model=model,
                    operation=charge_plan.operation,
                    request_dimensions=captured_rate_card_dimensions(
                        charge_plan=charge_plan,
                        model=model,
                        service_tier=_provider_batch_service_tier(charge_plan.provider),
                        billable_input_tokens=usage_tokens["input_tokens"],
                        cache_write_tokens=0,
                        cache_write_ttl=None,
                    ),
                    meter_quantities=base_quantities,
                )
            )
        for cache_ttl, quantity in cache_write_quantities.items():
            if not quantity:
                continue
            charges.append(
                price_provider_rate_card(
                    rate_card=rate_card,
                    model=model,
                    operation=charge_plan.operation,
                    request_dimensions=captured_rate_card_dimensions(
                        charge_plan=charge_plan,
                        model=model,
                        service_tier=_provider_batch_service_tier(charge_plan.provider),
                        billable_input_tokens=usage_tokens["input_tokens"],
                        cache_write_tokens=quantity,
                        cache_write_ttl=cache_ttl,
                    ),
                    meter_quantities={"cache_write_input_tokens": Decimal(quantity)},
                )
            )

    execution_charge = ExecutionCharge(
        source="rate_card",
        source_reference=rate_card.rate_card_id,
        lines=tuple(line for charge in charges for line in charge.lines),
        total=sum((charge.total for charge in charges), Decimal(0)),
    )

    meter_totals: dict[str, Decimal] = {}
    for line in execution_charge.lines:
        meter_totals[line.meter] = meter_totals.get(line.meter, Decimal(0)) + line.amount

    return {
        "input_cost_usd": meter_totals.get("input_tokens", Decimal(0)),
        "output_cost_usd": meter_totals.get("output_tokens", Decimal(0)),
        "cached_cost_usd": meter_totals.get("cached_input_tokens", Decimal(0)),
        "cache_write_cost_usd": meter_totals.get("cache_write_input_tokens", Decimal(0)),
        "total_cost_usd": execution_charge.total,
        "pricing_version": rate_card.source_version,
        "pricing_basis": {
            "pricing_source": "provider_rate_card",
            "cost_source": "published_rate",
            "rate_card_id": rate_card.rate_card_id,
            "rate_card_source": rate_card.source,
            "rate_card_digest": rate_card.digest,
            "service_tier": _provider_batch_service_tier(charge_plan.provider),
            "batch_cost_computation": "per_item" if len(usage_items) > 1 else "single_item",
            "batch_priced_item_count": len(usage_items),
            "batch_provider_models": sorted(provider_models),
            "batch_provider_reported_models": sorted(provider_reported_models),
        },
        "execution_charge": execution_charge,
    }


def _provider_receipt_breakdown(provider_cost: ProviderCostReceipt, *, model: str, provider: str) -> dict[str, Any]:
    """Price a terminal batch from the provider's own reported total."""
    execution_charge = ExecutionCharge(
        source="provider_receipt",
        source_reference=provider_cost.reference or provider_cost.source,
        lines=(
            BillableLineItem(
                meter="provider_batch_total",
                quantity=Decimal(1),
                unit="batch",
                unit_size=Decimal(1),
                unit_price=provider_cost.total_cost_usd,
                amount=provider_cost.total_cost_usd,
                dimensions={"model": model, "provider": provider, "service_tier": "batch"},
            ),
        ),
        total=provider_cost.total_cost_usd,
    )
    return {
        "input_cost_usd": Decimal(0),
        "output_cost_usd": Decimal(0),
        "cached_cost_usd": Decimal(0),
        "cache_write_cost_usd": Decimal(0),
        "total_cost_usd": provider_cost.total_cost_usd,
        "pricing_version": f"provider-receipt:{provider_cost.source}",
        "pricing_basis": {
            "request_cost_status": "complete",
            "cost_source": "provider_reported_total",
            "provider_reported_cost_source": provider_cost.source,
            "provider_reported_receipt_reference": provider_cost.reference,
            "service_tier": _provider_batch_service_tier(provider),
            "service_tier_pricing": "provider_reported",
        },
        "execution_charge": execution_charge,
    }


def _provider_zero_charge_breakdown(
    job_id: str, provider_metadata: dict[str, Any], *, model: str, provider: str
) -> dict[str, Any]:
    """Price a terminal batch at zero, proven by its exact provider batch id and complete item results."""
    provider_batch_id = provider_metadata.get("provider_batch_id")
    if type(provider_batch_id) is not str or not provider_batch_id or provider_batch_id != provider_batch_id.strip():
        raise ProviderBatchError(f"Provider batch {job_id} has no exact provider batch id for zero-charge proof")
    execution_charge = ExecutionCharge(
        source="provider_receipt",
        source_reference=provider_batch_id,
        lines=(
            BillableLineItem(
                meter="provider_batch_total",
                quantity=Decimal(1),
                unit="batch",
                unit_size=Decimal(1),
                unit_price=Decimal(0),
                amount=Decimal(0),
                dimensions={"model": model, "provider": provider, "service_tier": "batch"},
            ),
        ),
        total=Decimal(0),
    )
    return {
        "input_cost_usd": Decimal(0),
        "output_cost_usd": Decimal(0),
        "cached_cost_usd": Decimal(0),
        "cache_write_cost_usd": Decimal(0),
        "total_cost_usd": Decimal(0),
        "pricing_version": "provider-proof:terminal-results",
        "pricing_basis": {
            "request_cost_status": "complete",
            "cost_source": "provider_zero_charge_proof",
            "provider_cost_basis": "complete_terminal_item_results",
            "provider_cost_scope": "batch",
            "service_tier": _provider_batch_service_tier(provider),
        },
        "execution_charge": execution_charge,
    }
