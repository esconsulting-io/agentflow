"""Shared validation helpers for payload/field normalization."""

from __future__ import annotations

from typing import Any


def require_non_empty_str(value: Any, field_name: str) -> str:
    """Normalize ``value`` to a non-empty, stripped string or raise ``ValueError``.

    Rejects non-string inputs with a type-focused message and empty/whitespace-only
    strings with a presence-focused message, so callers can surface actionable
    validation errors without branching on the reason themselves.

    Args:
        value: Payload value to validate; expected to be a ``str``.
        field_name: Human-readable field identifier used in error messages.

    Returns:
        The input with leading/trailing whitespace removed.

    Raises:
        ValueError: If ``value`` is not a string, or is empty/whitespace only.
    """
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    normalized = value.strip()
    if not normalized:
        raise ValueError(f"{field_name} is required")
    return normalized


def require_int_range(value: Any, *, minimum: int, maximum: int, field_name: str) -> int:
    """Return ``value`` when it is an integer inside the inclusive range."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field_name} must be an integer")
    if not minimum <= value <= maximum:
        raise ValueError(f"{field_name} must be between {minimum} and {maximum}")
    return value
