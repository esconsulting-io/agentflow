"""Shared helpers for extracting provider usage and LiteLLM pricing metadata."""

from __future__ import annotations

from typing import Any


def usage_int(usage: Any, *keys: str) -> int:
    """Read the first numeric usage field available across dict/object shapes."""
    for key in keys:
        value = usage.get(key) if isinstance(usage, dict) else getattr(usage, key, None)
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
