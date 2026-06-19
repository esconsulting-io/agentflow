"""Shared helpers for extracting provider usage and LiteLLM pricing metadata."""

from __future__ import annotations

from typing import Any

import litellm


def usage_field(usage: Any, key: str) -> Any:
    """Read a raw usage field across dict/object shapes."""
    return usage.get(key) if isinstance(usage, dict) else getattr(usage, key, None)


def usage_int(usage: Any, *keys: str) -> int:
    """Read the first numeric usage field available across dict/object shapes."""
    for key in keys:
        value = usage_field(usage, key)
        if isinstance(value, bool):
            return int(value)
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


def embedding_input_cost_per_token(model: str) -> float | None:
    """Return the per-token input rate for an embedding model from LiteLLM's
    pricing table, or ``None`` when no rate is published.

    Embeddings are billed on input tokens only, so the batch and non-batch
    input rates are the only candidates.
    """
    for candidate in model_cost_candidates(model):
        data = litellm.model_cost.get(candidate, {})
        for rate_key in ("input_cost_per_token", "input_cost_per_token_batches"):
            rate = data.get(rate_key)
            if isinstance(rate, (int, float)) and rate >= 0:
                return float(rate)
    return None
