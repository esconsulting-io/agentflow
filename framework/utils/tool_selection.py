"""Shared validation rules for request-time tool allowlists."""

from __future__ import annotations

from typing import Any

# DoS-prevention bound on selected_tools payload size. MainAgent's surface
# (~60 tools + sub-agents today) leaves multi-year headroom under this cap.
SELECTED_TOOLS_MAX_ITEMS = 1000


def validate_selected_tools_override(value: Any) -> list[str] | None:
    """Return a valid selected-tools override, or ``None`` to preserve defaults.

    ``None`` and an empty list mean "do not override the agent's default tool
    set" for backend-owned automation/webhook config. A non-empty list must
    already contain exact tool names or ids.
    """
    if value is None:
        return None
    if not isinstance(value, list):
        raise ValueError("'selected_tools' must be a list of strings")
    if len(value) > SELECTED_TOOLS_MAX_ITEMS:
        raise ValueError(f"'selected_tools' cannot contain more than {SELECTED_TOOLS_MAX_ITEMS} entries")
    if not value:
        return None

    for item in value:
        if not isinstance(item, str):
            raise ValueError("'selected_tools' entries must be strings")
        if not item:
            raise ValueError("'selected_tools' cannot contain empty values")
        if item != item.strip():
            raise ValueError("'selected_tools' entries cannot include leading or trailing whitespace")
    return list(value)


__all__ = ["SELECTED_TOOLS_MAX_ITEMS", "validate_selected_tools_override"]
