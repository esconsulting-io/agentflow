"""Shared validation helpers for payload/field normalization."""

from __future__ import annotations

from datetime import datetime
import re
from typing import Annotated, Any

from pydantic import Field

from framework.exceptions import ToolError

EMAIL_PATTERN = r"^[^@\s]+@[^@\s]+\.[^@\s]+$"
EMAIL_RE = re.compile(EMAIL_PATTERN)
EmailAddress = Annotated[str, Field(pattern=EMAIL_PATTERN)]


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


def require_int_range_tool(value: Any, *, minimum: int, maximum: int, field_name: str, tool_name: str) -> int:
    """Return an inclusive-range integer or raise a non-retryable ``ToolError``."""
    try:
        return require_int_range(value, minimum=minimum, maximum=maximum, field_name=field_name)
    except ValueError as exc:
        raise ToolError(
            str(exc),
            tool_name=tool_name,
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        ) from exc


def require_non_empty_str_tool(value: Any, *, field_name: str, tool_name: str) -> str:
    """Return a stripped non-empty string or raise a non-retryable ``ToolError``."""
    try:
        return require_non_empty_str(value, field_name)
    except ValueError as exc:
        raise ToolError(
            str(exc),
            tool_name=tool_name,
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        ) from exc


def require_unpadded_str_tool(
    value: Any,
    *,
    field_name: str,
    tool_name: str,
    max_length: int | None = None,
) -> str:
    """Return a non-empty string with no surrounding whitespace."""
    if not isinstance(value, str) or not value.strip():
        raise ToolError(
            f"{field_name} is required",
            tool_name=tool_name,
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )
    if value != value.strip():
        raise ToolError(
            f"{field_name} cannot contain surrounding whitespace",
            tool_name=tool_name,
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )
    if max_length is not None and len(value) > max_length:
        raise ToolError(
            f"{field_name} cannot exceed {max_length} characters",
            tool_name=tool_name,
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )
    return value


def require_iso_datetime_tz(value: Any, *, field_name: str, tool_name: str) -> datetime:
    """Parse a timezone-aware ISO 8601 datetime."""
    if not isinstance(value, str) or not value:
        raise ToolError(
            f"{field_name} is required",
            tool_name=tool_name,
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )
    if value != value.strip():
        raise ToolError(
            f"{field_name} cannot contain surrounding whitespace",
            tool_name=tool_name,
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ToolError(
            f"{field_name} must be a valid ISO 8601 datetime",
            tool_name=tool_name,
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        ) from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ToolError(
            f"{field_name} must include a timezone offset or Z",
            tool_name=tool_name,
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )
    return parsed
