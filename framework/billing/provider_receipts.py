"""Canonical parsing and representation of provider-reported request charges."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
import hashlib
import json
from typing import Any

from framework.llm.model_registry import get_canonical_model_id
from framework.llm.provider_ids import OPENROUTER_PROVIDER_ID
from framework.llm.usage_helpers import usage_field
from framework.llm.utils import extract_provider

XAI_USD_TICKS_PER_DOLLAR = Decimal("10000000000")
_EXACT_RECEIPT_PROVIDERS = frozenset({OPENROUTER_PROVIDER_ID, "xai"})
PROVIDER_COST_RECEIPT_HIDDEN_KEY = "agentflow_provider_cost_receipt"


@dataclass(frozen=True, slots=True)
class ProviderCostReceipt:
    total_cost_usd: Decimal
    source: str
    reference: str | None = None


@dataclass(frozen=True)
class ProviderBillingEvidence:
    """Provider-owned billing data carried separately from model-generated output."""

    receipt: ProviderCostReceipt | None = None
    response_headers: Mapping[str, Any] = field(default_factory=dict)
    original_usage: Mapping[str, Any] | None = None


class InvalidProviderCostReceiptError(ValueError):
    """Raised when a provider exposes a receipt field with an invalid value."""


def attach_provider_cost_receipt(target: Any, receipt: ProviderCostReceipt) -> None:
    """Attach one exact receipt without overwriting conflicting evidence."""
    if (
        type(receipt.total_cost_usd) is not Decimal
        or not receipt.total_cost_usd.is_finite()
        or receipt.total_cost_usd < 0
    ):
        raise InvalidProviderCostReceiptError("Provider cost receipt amount is invalid")
    hidden_params = getattr(target, "_hidden_params", None)
    if hidden_params is None:
        hidden_params = {}
        target._hidden_params = hidden_params
    if not isinstance(hidden_params, dict):
        raise InvalidProviderCostReceiptError("Provider response hidden metadata is malformed")

    existing = hidden_params.get(PROVIDER_COST_RECEIPT_HIDDEN_KEY)
    if existing is None and PROVIDER_COST_RECEIPT_HIDDEN_KEY not in hidden_params:
        hidden_params[PROVIDER_COST_RECEIPT_HIDDEN_KEY] = receipt
        return
    if not isinstance(existing, ProviderCostReceipt):
        raise InvalidProviderCostReceiptError("Provider response contains a malformed exact cost receipt")
    if existing != receipt:
        raise InvalidProviderCostReceiptError("Provider response contains conflicting exact cost receipts")


def credential_reference(api_key: str) -> str:
    """Return a non-secret version reference for one provider credential."""
    if type(api_key) is not str or not api_key or api_key != api_key.strip():
        raise ValueError("Provider API key must be a non-empty, unpadded string")
    return f"sha256:{hashlib.sha256(api_key.encode()).hexdigest()}"


def provider_for_model(model_name: str) -> str | None:
    canonical_model = get_canonical_model_id(model_name) or model_name
    return extract_provider(canonical_model, default=None)


def requires_exact_provider_cost_receipt(model_name: str) -> bool:
    return provider_for_model(model_name) in _EXACT_RECEIPT_PROVIDERS


def _exact_non_negative_decimal(value: Any) -> Decimal | None:
    if isinstance(value, bool) or value is None:
        return None
    if not isinstance(value, (int, float, str, Decimal)):
        return None
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return amount if amount.is_finite() and amount >= 0 else None


def _hidden_additional_headers(result: Any | None) -> Mapping[str, Any]:
    evidence = getattr(result, "billing_evidence", None)
    if isinstance(evidence, ProviderBillingEvidence):
        return evidence.response_headers
    hidden_params = getattr(result, "_hidden_params", None)
    if not isinstance(hidden_params, dict):
        return {}
    headers = hidden_params.get("additional_headers")
    return headers if isinstance(headers, dict) else {}


def openrouter_generation_id(result: Any | None) -> str | None:
    headers = _hidden_additional_headers(result)
    for key in ("x-generation-id", "X-Generation-Id"):
        value = headers.get(key)
        if isinstance(value, str) and value:
            return value
    response_id = usage_field(result, "id") if result is not None else None
    if isinstance(response_id, str) and response_id:
        return response_id
    return None


def openrouter_request_id(result: Any | None) -> str | None:
    headers = _hidden_additional_headers(result)
    for key in ("x-request-id", "X-Request-Id", "request-id", "Request-Id"):
        value = headers.get(key)
        if isinstance(value, str) and value:
            return value
    response_request_id = usage_field(result, "request_id") if result is not None else None
    return response_request_id if isinstance(response_request_id, str) and response_request_id else None


def _openrouter_cost_receipt(result: Any | None, usage: Any | None) -> ProviderCostReceipt | None:
    hidden_params = getattr(result, "_hidden_params", None)
    captured = hidden_params.get(PROVIDER_COST_RECEIPT_HIDDEN_KEY) if isinstance(hidden_params, dict) else None
    captured_present = isinstance(hidden_params, dict) and PROVIDER_COST_RECEIPT_HIDDEN_KEY in hidden_params
    evidence = getattr(result, "billing_evidence", None)
    if isinstance(evidence, ProviderBillingEvidence):
        captured = evidence.receipt
        captured_present = captured is not None
    if captured_present and not isinstance(captured, ProviderCostReceipt):
        raise InvalidProviderCostReceiptError("OpenRouter response contains a malformed exact cost receipt")
    if isinstance(captured, ProviderCostReceipt) and (
        type(captured.total_cost_usd) is not Decimal
        or not captured.total_cost_usd.is_finite()
        or captured.total_cost_usd < 0
    ):
        raise InvalidProviderCostReceiptError("OpenRouter exact cost receipt is invalid")
    raw_usage_cost = usage_field(usage, "cost") if usage is not None else None
    raw_header_cost = _hidden_additional_headers(result).get("llm_provider-x-litellm-response-cost")
    # Pinned LiteLLM converts OpenRouter's JSON decimal to ``float`` before
    # exposing both usage.cost and this hidden metadata field. The chat transport
    # adapter must attach the exact raw-JSON receipt before this fallback runs.
    usage_cost = None if isinstance(raw_usage_cost, float) else _exact_non_negative_decimal(raw_usage_cost)
    header_cost = None if isinstance(raw_header_cost, float) else _exact_non_negative_decimal(raw_header_cost)
    if raw_usage_cost is not None and not isinstance(raw_usage_cost, float) and usage_cost is None:
        raise InvalidProviderCostReceiptError("OpenRouter usage.cost is invalid")
    if raw_header_cost is not None and not isinstance(raw_header_cost, float) and header_cost is None:
        raise InvalidProviderCostReceiptError("OpenRouter response cost header is invalid")

    if isinstance(captured, ProviderCostReceipt):
        if any(
            exact_cost is not None and exact_cost != captured.total_cost_usd for exact_cost in (usage_cost, header_cost)
        ):
            raise InvalidProviderCostReceiptError("OpenRouter exact cost sources are conflicting")
        return captured

    # Exact decimal text may still be supplied by a transport adapter or test
    # double that preserved the raw JSON value. Prefer it over usage metadata.
    if header_cost is not None:
        if usage_cost is not None and usage_cost != header_cost:
            raise InvalidProviderCostReceiptError("OpenRouter exact cost sources are conflicting")
        return ProviderCostReceipt(
            header_cost,
            "response_header",
            openrouter_generation_id(result) or openrouter_request_id(result),
        )
    if usage_cost is not None:
        return ProviderCostReceipt(
            usage_cost,
            "usage.cost",
            openrouter_generation_id(result) or openrouter_request_id(result),
        )
    return None


def openrouter_receipt_from_json(content: bytes | str, *, source: str) -> ProviderCostReceipt | None:
    try:
        payload = json.loads(
            content,
            parse_float=Decimal,
            parse_int=Decimal,
            parse_constant=Decimal,
        )
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None

    usage = payload.get("usage") if isinstance(payload, dict) else None
    if not isinstance(usage, dict) or "cost" not in usage:
        return None

    amount = usage["cost"]
    if type(amount) is not Decimal or not amount.is_finite() or amount < 0:
        raise InvalidProviderCostReceiptError("OpenRouter chat response contained an invalid usage.cost")
    reference = payload.get("id") if isinstance(payload, dict) else None
    return ProviderCostReceipt(
        total_cost_usd=amount,
        source=source,
        reference=reference if isinstance(reference, str) and reference else None,
    )


def openrouter_embedding_receipt_from_response(content: bytes) -> ProviderCostReceipt | None:
    """Parse OpenRouter's embedding charge before LiteLLM narrows JSON numbers to float."""
    try:
        payload = json.loads(content, parse_float=Decimal)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise InvalidProviderCostReceiptError("OpenRouter embedding response was not valid JSON") from exc
    usage = payload.get("usage") if isinstance(payload, dict) else None
    if not isinstance(usage, dict) or "cost" not in usage:
        return None
    amount = _exact_non_negative_decimal(usage["cost"])
    if amount is None:
        raise InvalidProviderCostReceiptError("OpenRouter embedding response contained an invalid usage.cost")
    reference = payload.get("id") if isinstance(payload, dict) else None
    return ProviderCostReceipt(
        amount,
        "embedding_response.usage.cost",
        reference if isinstance(reference, str) and reference else None,
    )


def usd_from_xai_ticks(value: Any) -> Decimal | None:
    if type(value) is not int or value < 0:
        return None
    return Decimal(value) / XAI_USD_TICKS_PER_DOLLAR


def _xai_usage_candidates(result: Any | None, usage: Any | None) -> list[tuple[str, Any]]:
    candidates: list[tuple[str, Any]] = []
    if usage is not None:
        candidates.append(("usage", usage))
    result_usage = usage_field(result, "usage") if result is not None else None
    if result_usage is not None and result_usage is not usage:
        candidates.append(("usage", result_usage))
    evidence = getattr(result, "billing_evidence", None)
    if isinstance(evidence, ProviderBillingEvidence) and evidence.original_usage is not None:
        candidates.append(("raw.usage", evidence.original_usage))
    hidden_params = getattr(result, "_hidden_params", None)
    if isinstance(hidden_params, dict):
        original_response = hidden_params.get("original_response")
        original_usage = usage_field(original_response, "usage") if original_response is not None else None
        if original_usage is not None:
            candidates.append(("raw.usage", original_usage))
    return candidates


def _xai_cost_receipt(result: Any | None, usage: Any | None) -> ProviderCostReceipt | None:
    receipts: list[tuple[str, Decimal]] = []
    for source, candidate in _xai_usage_candidates(result, usage):
        raw_ticks = usage_field(candidate, "cost_in_usd_ticks")
        if raw_ticks is None:
            continue
        cost = usd_from_xai_ticks(raw_ticks)
        if cost is None:
            raise InvalidProviderCostReceiptError(f"xAI {source}.cost_in_usd_ticks is invalid")
        receipts.append((source, cost))
    if not receipts:
        return None
    if any(cost != receipts[0][1] for _, cost in receipts[1:]):
        raise InvalidProviderCostReceiptError("xAI raw and adapted cost_in_usd_ticks values are conflicting")
    reference = usage_field(result, "id") if result is not None else None
    return ProviderCostReceipt(
        receipts[0][1],
        f"{receipts[0][0]}.cost_in_usd_ticks",
        reference if isinstance(reference, str) and reference else None,
    )


def provider_cost_receipt(
    *,
    requested_model_name: str,
    result: Any | None = None,
    usage: Any | None = None,
) -> ProviderCostReceipt | None:
    """Return an exact provider-native charge, or ``None`` if none is valid."""
    provider = provider_for_model(requested_model_name)
    if provider == OPENROUTER_PROVIDER_ID:
        return _openrouter_cost_receipt(result, usage)
    if provider == "xai":
        return _xai_cost_receipt(result, usage)
    return None


def xai_batch_cost_receipt(
    provider_metadata: dict[str, Any],
    item_results: list[dict[str, Any]],
) -> ProviderCostReceipt | None:
    """Return the exact aggregate xAI batch charge.

    An aggregate receipt is authoritative when present. Otherwise every usage
    item, including a zero-token item, must carry its own exact tick receipt so
    summing cannot silently omit a completed call.
    """
    cost_breakdown = provider_metadata.get("cost_breakdown")
    if isinstance(cost_breakdown, dict):
        for key in ("total_cost_usd_ticks", "total_cost_ticks"):
            if key not in cost_breakdown:
                continue
            cost = usd_from_xai_ticks(cost_breakdown[key])
            if cost is None:
                raise InvalidProviderCostReceiptError(f"xAI provider batch has invalid aggregate {key}")
            reference = provider_metadata.get("provider_batch_id") or provider_metadata.get("id")
            return ProviderCostReceipt(
                cost,
                f"cost_breakdown.{key}",
                reference if isinstance(reference, str) and reference else None,
            )

    item_costs: list[Decimal] = []
    for index, result in enumerate(item_results):
        if not isinstance(result, dict):
            raise InvalidProviderCostReceiptError(f"xAI provider batch item {index} is malformed")
        usage = result.get("usage")
        if usage is None:
            raise InvalidProviderCostReceiptError(f"xAI provider batch item {index} has no exact cost evidence")
        if not isinstance(usage, dict):
            raise InvalidProviderCostReceiptError(f"xAI provider batch usage item {index} is malformed")
        cost = usd_from_xai_ticks(usage.get("cost_in_usd_ticks"))
        if cost is None:
            raise InvalidProviderCostReceiptError(
                f"xAI provider batch usage item {index} has missing or invalid cost_in_usd_ticks"
            )
        item_costs.append(cost)

    if not item_costs:
        return None
    reference = provider_metadata.get("provider_batch_id") or provider_metadata.get("id")
    return ProviderCostReceipt(
        sum(item_costs, Decimal(0)),
        "usage.cost_in_usd_ticks",
        reference if isinstance(reference, str) and reference else None,
    )


def with_openrouter_receipt(
    pricing_basis: dict[str, Any],
    *,
    requested_model_name: str,
    observed_model_name: str,
    result: Any | None = None,
    usage: Any | None = None,
    receipt: ProviderCostReceipt | None = None,
) -> dict[str, Any]:
    if provider_for_model(requested_model_name) != OPENROUTER_PROVIDER_ID:
        return pricing_basis
    annotated = dict(pricing_basis)
    annotated["router_provider"] = OPENROUTER_PROVIDER_ID
    annotated["requested_model_name"] = requested_model_name
    if observed_model_name and observed_model_name != requested_model_name:
        annotated["observed_provider_model_name"] = observed_model_name
    provider_cost = receipt or provider_cost_receipt(
        requested_model_name=requested_model_name, result=result, usage=usage
    )
    if provider_cost is not None:
        annotated["openrouter_reported_cost_usd"] = str(provider_cost.total_cost_usd)
        annotated["provider_reported_cost"] = True
        annotated["provider_reported_cost_source"] = provider_cost.source
    generation_id = openrouter_generation_id(result)
    if generation_id is not None:
        annotated["openrouter_generation_id"] = generation_id
    return annotated


def pricing_basis_for_usage(
    pricing_basis: dict[str, Any],
    *,
    requested_service_tier: str | None,
    actual_service_tier: str | None,
    provider_reported_service_tier: str | None,
    requested_model_name: str,
    observed_model_name: str,
    result: Any | None = None,
    usage: Any | None = None,
    receipt: ProviderCostReceipt | None = None,
) -> dict[str, Any]:
    """Record the dispatch tier and any provider receipt identically for chat, Responses and streaming."""
    return with_openrouter_receipt(
        {
            **pricing_basis,
            "requested_service_tier": requested_service_tier or "default",
            "actual_service_tier": actual_service_tier or requested_service_tier or "default",
            "provider_reported_service_tier": provider_reported_service_tier,
            "service_tier_source": "provider" if provider_reported_service_tier else "requested",
        },
        requested_model_name=requested_model_name,
        observed_model_name=observed_model_name,
        result=result,
        usage=usage,
        receipt=receipt,
    )
