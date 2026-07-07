"""Shared helpers for account-research source integrations."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta, timezone
import json
from math import isfinite
from typing import Any
from urllib.parse import urlparse

from framework.security.redaction import redact_text, redact_value
from framework.services.tenant_external_api_key_service import resolve_external_api_key


def duration_seconds(start_time: datetime) -> float:
    """Seconds elapsed since `start_time` (UTC-aware)."""
    return (datetime.now(timezone.utc) - start_time).total_seconds()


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


def source_failure(source: str, error: str, start_time: datetime | None = None, **extra: Any) -> dict[str, Any]:
    """Build the canonical ``{success: False, error, source}`` payload.

    Extra keys (``status_code``, ``domain``, ``company_name`` etc.) are merged so
    callers can attach the same diagnostic context they always have.
    """
    payload: dict[str, Any] = {
        "success": False,
        "error": error,
        "source": source,
    }
    if start_time is not None:
        payload["duration_seconds"] = duration_seconds(start_time)
    payload.update(extra)
    return payload


async def resolve_required_source_key(
    provider: str,
    source_label: str,
    start_time: datetime | None = None,
    missing_message: str | None = None,
    **extra: Any,
) -> tuple[str | None, dict[str, Any] | None]:
    key = await resolve_external_api_key(provider)
    if not key:
        return None, source_failure(
            source_label,
            missing_message or f"{source_label} key is not configured",
            start_time,
            **extra,
        )
    return key, None


def redact_transport_error(
    exc: BaseException,
    redact_text_fn: Callable[[str], str] = lambda value: redact_text(str(value), max_chars=500),
) -> str:
    """Format a non-status httpx/JSON error message without leaking secrets."""
    return redact_text_fn(f"{type(exc).__name__}: {exc}")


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


def is_cache_fresh(generated_at: Any, *, max_age_days: int) -> bool:
    """Return True when ``generated_at`` is within ``max_age_days`` of now."""
    generated_at_dt = parse_cache_timestamp(generated_at)
    if generated_at_dt is None:
        return False
    return datetime.now(timezone.utc) - generated_at_dt <= timedelta(days=max_age_days)


def parse_cache_timestamp(value: Any) -> datetime | None:
    """Coerce a cached timestamp value to a UTC ``datetime`` or ``None``."""
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    if not candidate:
        return None
    if candidate.upper().endswith("Z"):
        candidate = f"{candidate[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        return None
    return parsed.astimezone(timezone.utc) if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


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


def format_source_http_error(
    exc: Any,
    *,
    status_messages: dict[int, str],
    default: str | None = None,
    message_keys: tuple[str, ...] = ("detail", "message", "error"),
) -> str:
    status_code = exc.response.status_code
    base = status_messages.get(status_code) or default or f"HTTP {status_code}: {exc.response.reason_phrase}"
    return redacted_http_error_message(exc.response, default=base, message_keys=message_keys)
