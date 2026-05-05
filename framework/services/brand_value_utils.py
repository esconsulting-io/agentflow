"""Shared value-shape helpers for brand profile rendering and autofill."""

from __future__ import annotations

from typing import Any


def has_brand_value(value: Any) -> bool:
    """Return whether ``value`` contains meaningful brand data."""
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, dict):
        return any(has_brand_value(item) for item in value.values())
    if isinstance(value, list | tuple | set):
        return any(has_brand_value(item) for item in value)
    return bool(value)
