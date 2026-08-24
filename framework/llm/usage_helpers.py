"""Shared helpers for extracting provider usage and LiteLLM pricing metadata."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, TypedDict

import litellm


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


def litellm_model_cost_pricing_version() -> str:
    return f"litellm.model_cost:{getattr(litellm, '__version__', 'unknown')}"


def _non_bool_decimal(value: Any) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None
    try:
        rate = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return rate if rate.is_finite() else None


def _pricing_metadata(data: dict[str, Any]) -> tuple[str, str, str]:
    """Return provenance for a LiteLLM rate entry.

    AgentFlow's catalog projection deliberately uses LiteLLM's established
    map shape as an adapter, but it must not lose the provider rate-card
    snapshot that produced the entry. Built-in LiteLLM entries retain their
    package-version provenance.
    """
    projected_source = data.get("agentflow_cost_source")
    projected_version = data.get("agentflow_pricing_version")
    if isinstance(projected_source, str) and projected_source.strip():
        pricing_version = projected_version if isinstance(projected_version, str) and projected_version else None
        return "litellm.model_cost", projected_source, pricing_version or litellm_model_cost_pricing_version()
    return "litellm.model_cost", "litellm_model_cost", litellm_model_cost_pricing_version()


def embedding_input_pricing(model: str) -> LiteLLMUnitPricing | None:
    """Return embedding input-token pricing metadata from LiteLLM's table."""
    for candidate in model_cost_candidates(model):
        data = litellm.model_cost.get(candidate, {})
        for rate_key in ("input_cost_per_token", "input_cost_per_token_batches"):
            rate = _non_bool_decimal(data.get(rate_key))
            if rate is not None and rate >= 0:
                pricing_source, cost_source, pricing_version = _pricing_metadata(data)
                return {
                    "basis": "token",
                    "rate": rate,
                    "rate_key": rate_key,
                    "model_cost_key": candidate,
                    "pricing_source": pricing_source,
                    "cost_source": cost_source,
                    "pricing_version": pricing_version,
                }
    return None


def embedding_input_cost_per_token(model: str) -> Decimal | None:
    """Return the per-token input rate for an embedding model from LiteLLM's
    pricing table, or ``None`` when no rate is published.

    Embeddings are billed on input tokens only, so the batch and non-batch
    input rates are the only candidates.
    """
    pricing = embedding_input_pricing(model)
    return pricing["rate"] if pricing else None


def rerank_input_pricing(model: str) -> LiteLLMUnitPricing | None:
    """Return token or query pricing metadata for rerank models."""
    for candidate in model_cost_candidates(model):
        data = litellm.model_cost.get(candidate, {})
        token_rate = _non_bool_decimal(data.get("input_cost_per_token"))
        if token_rate is not None and token_rate > 0:
            pricing_source, cost_source, pricing_version = _pricing_metadata(data)
            return {
                "basis": "token",
                "rate": token_rate,
                "rate_key": "input_cost_per_token",
                "model_cost_key": candidate,
                "pricing_source": pricing_source,
                "cost_source": cost_source,
                "pricing_version": pricing_version,
            }
        for rate_key in ("input_cost_per_query", "input_cost_per_search_unit"):
            query_rate = _non_bool_decimal(data.get(rate_key))
            if query_rate is not None and query_rate > 0:
                pricing_source, cost_source, pricing_version = _pricing_metadata(data)
                return {
                    "basis": "query",
                    "rate": query_rate,
                    "rate_key": rate_key,
                    "model_cost_key": candidate,
                    "pricing_source": pricing_source,
                    "cost_source": cost_source,
                    "pricing_version": pricing_version,
                }
        if token_rate == 0:
            pricing_source, cost_source, pricing_version = _pricing_metadata(data)
            return {
                "basis": "token",
                "rate": Decimal(0),
                "rate_key": "input_cost_per_token",
                "model_cost_key": candidate,
                "pricing_source": pricing_source,
                "cost_source": cost_source,
                "pricing_version": pricing_version,
            }
    return None
