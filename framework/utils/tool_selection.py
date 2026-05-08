"""Shared normalization rules for request-time tool allowlists."""

from __future__ import annotations

from typing import Any


def normalize_selected_tools_override(value: Any, *, strict: bool = False) -> list[str] | None:
    """Return a cleaned selected-tools override, or ``None`` to preserve defaults.

    ``None`` and empty/blank-only lists mean "do not override the agent's
    default tool set" for backend-owned automation/webhook config. A non-empty
    list is trimmed and compacted before crossing service boundaries.
    """
    if value is None:
        return None
    if not isinstance(value, list):
        if strict:
            raise ValueError("'selected_tools' must be a list of strings")
        return None

    normalized: list[str] = []
    for item in value:
        if not isinstance(item, str):
            if strict:
                raise ValueError("'selected_tools' entries must be strings")
            continue
        stripped = item.strip()
        if stripped:
            normalized.append(stripped)
    return normalized or None


__all__ = ["normalize_selected_tools_override"]
