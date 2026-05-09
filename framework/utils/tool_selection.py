"""Shared normalization rules for request-time tool allowlists."""

from __future__ import annotations

from typing import Any

# DoS-prevention bound on selected_tools payload size. MainAgent's surface
# (~60 tools + sub-agents today) leaves multi-year headroom under this cap.
SELECTED_TOOLS_MAX_ITEMS = 1000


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
    if len(value) > SELECTED_TOOLS_MAX_ITEMS:
        if strict:
            raise ValueError(f"'selected_tools' cannot contain more than {SELECTED_TOOLS_MAX_ITEMS} entries")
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


__all__ = ["SELECTED_TOOLS_MAX_ITEMS", "normalize_selected_tools_override"]
