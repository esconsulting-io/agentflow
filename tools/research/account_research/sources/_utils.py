"""Shared helpers for account-research source integrations."""

from __future__ import annotations

from collections.abc import Callable
import json
from math import isfinite
from typing import Any
from urllib.parse import urlparse

from framework.security.redaction import redact_text, redact_value


def domain_from_url(value: str | None) -> str | None:
    """Return a bare hostname from a URL-like value."""
    if not value:
        return None

    candidate = value.strip().lower()
    if not candidate:
        return None

    if "://" not in candidate:
        candidate = f"https://{candidate}"

    parsed = urlparse(candidate)
    if parsed.username or parsed.password:
        return None

    try:
        hostname = parsed.hostname
    except ValueError:
        return None

    domain = (hostname or "").strip(".")
    if domain.startswith("www."):
        domain = domain[4:]

    labels = domain.split(".")
    if (
        len(labels) < 2
        or not labels[-1].isalpha()
        or len(labels[-1]) < 2
        or any(
            not label
            or len(label) > 63
            or label.startswith("-")
            or label.endswith("-")
            or not all(char.isalnum() or char == "-" for char in label)
            for label in labels
        )
    ):
        return None
    return domain


def json_int(value: Any, *, default: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return value


def finite_json_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if isfinite(number) else None


def preview_text(value: object, max_chars: int = 500) -> str | None:
    """Collapse whitespace and truncate text to a stable preview length."""
    if not isinstance(value, str) or not value.strip():
        return None

    compact = " ".join(value.split())
    if len(compact) <= max_chars:
        return compact
    if max_chars <= 3:
        return compact[:max_chars]
    return f"{compact[: max_chars - 3].rstrip()}..."


def redacted_http_error(response: Any, redact_text_fn: Callable[[str], str]) -> str:
    """Format an HTTP error body without leaking provider credentials."""
    try:
        body = response.json()
    except ValueError:
        body_text = redact_text_fn(str(getattr(response, "text", "")))
    else:
        redacted_body = redact_value(body, max_depth=4, max_items=20, max_string=500)
        try:
            body_text = json.dumps(redacted_body, sort_keys=True, default=str)
        except (TypeError, ValueError):
            body_text = str(redacted_body)
        body_text = redact_text_fn(body_text)

    return f"HTTP {getattr(response, 'status_code', 'unknown')}: {body_text}"


def redacted_http_error_message(
    response: Any,
    *,
    default: str,
    message_keys: tuple[str, ...] = ("detail", "message", "error"),
) -> str:
    """Append a redacted provider message from a JSON error body when present."""
    try:
        payload = response.json()
    except ValueError:
        return default

    if not isinstance(payload, dict):
        return default

    for key in message_keys:
        message = payload.get(key)
        if isinstance(message, str) and message.strip():
            return f"{default}: {redact_text(str(message), max_chars=500)}"

    errors = payload.get("errors")
    if isinstance(errors, list) and errors:
        first_error = errors[0]
        if isinstance(first_error, dict):
            message = first_error.get("message") or first_error.get("detail")
            if isinstance(message, str) and message.strip():
                return f"{default}: {redact_text(message, max_chars=500)}"

    return default
