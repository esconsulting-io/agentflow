"""Shared helpers for provider usage and reviewed code-owned operation prices."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, TypedDict


class LiteLLMUnitPricing(TypedDict):
    basis: str
    rate: Decimal
    rate_key: str
    model_cost_key: str
    pricing_source: str
    cost_source: str
    pricing_version: str


def usage_field(usage: Any, key: str) -> Any:
    """Read a raw usage field across dict/object shapes."""
    return usage.get(key) if isinstance(usage, dict) else getattr(usage, key, None)


def usage_details(usage: Any, *keys: str) -> Any | None:
    """Read the first present nested usage detail object."""
    for key in keys:
        details = usage_field(usage, key)
        if details is None:
            continue
        if isinstance(details, dict) or hasattr(details, "__dict__") or hasattr(details, "model_dump"):
            return details
        raise ValueError(f"Usage detail field must be an object: {key}")
    return None


def usage_int(usage: Any, *keys: str) -> int:
    """Read the first numeric usage field available across dict/object shapes."""
    for key in keys:
        value = usage_field(usage, key)
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
            raise ValueError(f"Usage field(s) must be non-negative integer counts: {key}")
        if isinstance(value, float) and not value.is_integer():
            raise ValueError(f"Usage field(s) must be non-negative integer counts: {key}")
        if isinstance(value, (int, float)):
            return int(value)
    return 0


def model_cost_candidates(model: str) -> list[str]:
    """Return LiteLLM model_cost lookup keys for provider-prefixed and bare IDs."""
    candidates = [model, model.lower()]
    if "/" in model:
        suffix = model.rsplit("/", 1)[1]
        candidates.extend([suffix, suffix.lower()])
    return list(dict.fromkeys(candidates))


def _operation_input_pricing(model: str, operation: str) -> LiteLLMUnitPricing | None:
    from framework.llm.operation_catalog import OPERATION_CATALOG_DIGEST, OPERATION_PRICES

    for candidate in model_cost_candidates(model):
        price = OPERATION_PRICES.get(candidate)
        if price is not None and price.operation == operation:
            basis = "token" if price.unit == "token" else "query"
            return {
                "basis": basis,
                "rate": price.unit_price / price.unit_size,
                "rate_key": price.meter,
                "model_cost_key": candidate,
                "pricing_source": "code_model_catalog",
                "cost_source": "code_model_catalog",
                "pricing_version": OPERATION_CATALOG_DIGEST,
            }
    return None


def embedding_input_pricing(model: str) -> LiteLLMUnitPricing | None:
    """Return only reviewed JSON embedding prices, never LiteLLM fallback rates."""
    return _operation_input_pricing(model, "embedding")


def embedding_input_cost_per_token(model: str) -> Decimal | None:
    pricing = embedding_input_pricing(model)
    return pricing["rate"] if pricing else None


def rerank_input_pricing(model: str) -> LiteLLMUnitPricing | None:
    """Uncatalogued rerank models are unavailable until reviewed prices are added."""
    return _operation_input_pricing(model, "rerank")
