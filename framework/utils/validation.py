"""Shared validation helpers for payload and field contracts."""

from __future__ import annotations

from datetime import datetime
import re
from typing import Annotated, Any

from pydantic import Field

from framework.exceptions import ToolError

EMAIL_PATTERN = r"^[^@\s]+@[^@\s]+\.[^@\s]+$"
EMAIL_RE = re.compile(EMAIL_PATTERN)
EmailAddress = Annotated[str, Field(pattern=EMAIL_PATTERN)]

DOMAIN_PATTERN = r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$"
ResearchDomain = Annotated[
    str,
    Field(
        min_length=1,
        max_length=253,
        pattern=DOMAIN_PATTERN,
        description="Bare company domain, e.g. example.com. Do not pass a URL or path.",
    ),
]
_DOMAIN_RE = re.compile(DOMAIN_PATTERN)


def require_domain(value: Any, *, field_name: str = "domain") -> str:
    """Validate the existing bare-domain research parameter contract."""
    if not isinstance(value, str) or not value:
        raise ValueError(f"{field_name} must be a domain name")
    if value != value.strip():
        raise ValueError(f"{field_name} must not contain surrounding whitespace")
    domain = value.lower()
    if "://" in domain or "/" in domain or "@" in domain or ":" in domain or not _DOMAIN_RE.fullmatch(domain):
        raise ValueError(f"{field_name} must be a bare domain like example.com")
    return domain


def require_non_empty_str(value: Any, field_name: str) -> str:
    """Strip surrounding whitespace from a string and return it, or raise ``ValueError`` if nothing remains.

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
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{field_name} is required")
    return stripped


def validate_unique_string_list(
    value: Any,
    *,
    list_label: str,
    item_label: str,
    error: type[ValueError],
) -> list[str]:
    """Return ``value`` when it is a list of unique, non-blank strings without surrounding whitespace.

    Every violation raises ``error``; ``list_label`` names the list and ``item_label`` names one entry.
    """
    if not isinstance(value, list):
        raise error(f"{list_label} must be a list")
    seen: set[str] = set()
    for index, item in enumerate(value):
        if not isinstance(item, str):
            raise error(f"{item_label} at index {index} must be a string; got {type(item).__name__}")
        if not item:
            raise error(f"{item_label} at index {index} cannot be blank")
        if item != item.strip():
            raise error(f"{item_label} at index {index} cannot contain leading or trailing whitespace")
        if item in seen:
            raise error(f"duplicate {item_label} {item!r}")
        seen.add(item)
    return list(value)


def require_int_range(value: Any, *, minimum: int, maximum: int, field_name: str) -> int:
    """Return ``value`` when it is an integer inside the inclusive range."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field_name} must be an integer")
    if not minimum <= value <= maximum:
        raise ValueError(f"{field_name} must be between {minimum} and {maximum}")
    return value


def validate_integer_range(value: Any, *, minimum: int, maximum: int, field_name: str, tool_name: str) -> int:
    """Validate an inclusive-range integer or raise a non-retryable ``ToolError``."""
    try:
        return require_int_range(value, minimum=minimum, maximum=maximum, field_name=field_name)
    except ValueError as exc:
        raise ToolError(
            str(exc),
            tool_name=tool_name,
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        ) from exc


def _validation_error(message: str, *, tool_name: str, error_type: str = "VALIDATION_ERROR") -> ToolError:
    return ToolError(
        message,
        tool_name=tool_name,
        is_retryable=False,
        error_type=error_type,
    )


def validate_exact_string(
    value: Any,
    *,
    field_name: str,
    tool_name: str,
    max_length: int | None = None,
    error_type: str = "VALIDATION_ERROR",
) -> str:
    """Validate a non-empty string with no surrounding whitespace."""
    if not isinstance(value, str):
        raise _validation_error(f"{field_name} must be a string", tool_name=tool_name, error_type=error_type)
    if not value.strip():
        raise _validation_error(f"{field_name} is required", tool_name=tool_name, error_type=error_type)
    if value != value.strip():
        raise _validation_error(
            f"{field_name} cannot contain surrounding whitespace", tool_name=tool_name, error_type=error_type
        )
    if max_length is not None and len(value) > max_length:
        raise _validation_error(
            f"{field_name} cannot exceed {max_length} characters", tool_name=tool_name, error_type=error_type
        )
    return value


def require_iso_datetime_tz(value: Any, *, field_name: str) -> datetime:
    """Parse an exact timezone-aware ISO 8601 datetime, or raise ``ValueError``."""
    if not isinstance(value, str) or not value:
        raise ValueError(f"{field_name} is required")
    if value != value.strip():
        raise ValueError(f"{field_name} cannot contain surrounding whitespace")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{field_name} must be a valid ISO 8601 datetime") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{field_name} must include a timezone offset or Z")
    return parsed


def validate_iso_datetime_tz(value: Any, *, field_name: str, tool_name: str) -> datetime:
    """Parse a timezone-aware ISO 8601 datetime or raise a non-retryable ``ToolError``."""
    try:
        return require_iso_datetime_tz(value, field_name=field_name)
    except ValueError as exc:
        raise _validation_error(str(exc), tool_name=tool_name) from exc
