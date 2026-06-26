"""Shared helpers for extracting provider usage and LiteLLM pricing metadata."""

from __future__ import annotations

from typing import Any, TypedDict

import litellm


class LiteLLMUnitPricing(TypedDict):
    basis: str
    rate: float
    rate_key: str
    model_cost_key: str
    pricing_source: str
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


def _non_bool_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def embedding_input_pricing(model: str) -> LiteLLMUnitPricing | None:
    """Return embedding input-token pricing metadata from LiteLLM's table."""
    for candidate in model_cost_candidates(model):
        data = litellm.model_cost.get(candidate, {})
        for rate_key in ("input_cost_per_token", "input_cost_per_token_batches"):
            rate = _non_bool_number(data.get(rate_key))
            if rate is not None and rate >= 0:
                return {
                    "basis": "token",
                    "rate": rate,
                    "rate_key": rate_key,
                    "model_cost_key": candidate,
                    "pricing_source": "litellm.model_cost",
                    "pricing_version": litellm_model_cost_pricing_version(),
                }
    return None


def embedding_input_cost_per_token(model: str) -> float | None:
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
        token_rate = _non_bool_number(data.get("input_cost_per_token"))
        if token_rate is not None and token_rate > 0:
            return {
                "basis": "token",
                "rate": token_rate,
                "rate_key": "input_cost_per_token",
                "model_cost_key": candidate,
                "pricing_source": "litellm.model_cost",
                "pricing_version": litellm_model_cost_pricing_version(),
            }
        for rate_key in ("input_cost_per_query", "input_cost_per_search_unit"):
            query_rate = _non_bool_number(data.get(rate_key))
            if query_rate is not None and query_rate > 0:
                return {
                    "basis": "query",
                    "rate": query_rate,
                    "rate_key": rate_key,
                    "model_cost_key": candidate,
                    "pricing_source": "litellm.model_cost",
                    "pricing_version": litellm_model_cost_pricing_version(),
                }
        if token_rate == 0:
            return {
                "basis": "token",
                "rate": 0.0,
                "rate_key": "input_cost_per_token",
                "model_cost_key": candidate,
                "pricing_source": "litellm.model_cost",
                "pricing_version": litellm_model_cost_pricing_version(),
            }
    return None
