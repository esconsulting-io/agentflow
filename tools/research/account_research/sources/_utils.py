"""Shared helpers for account-research source integrations."""

from __future__ import annotations

from collections.abc import Callable
import json
import re
from typing import Any
from urllib.parse import urlparse

from framework.security.redaction import redact_value


def normalize_domain(value: str | None) -> str | None:
    """Normalize a URL, domain, or email address into a bare domain."""
    if not value:
        return None

    candidate = value.strip().lower()
    if not candidate:
        return None

    if "://" not in candidate:
        candidate = f"https://{candidate}"

    parsed = urlparse(candidate)
    domain = parsed.netloc or parsed.path
    domain = domain.split("@")[-1].split(":")[0].strip(".")
    if domain.startswith("www."):
        domain = domain[4:]

    if not re.match(r"^[a-z0-9.-]+\.[a-z]{2,}$", domain):
        return None
    return domain


def clamp_int(value: Any, *, minimum: int, maximum: int, default: int) -> int:
    """Coerce a provider-bound knob into an inclusive integer range.

    Source integrations get ``max_results`` / ``lookback_days`` straight
    from LLM tool calls; a non-coercible or boolean argument falls back to
    ``default`` instead of erroring, and an out-of-range integer is clamped
    to the nearest bound so the upstream request stays valid.
    """
    if isinstance(value, bool):
        parsed = default
    else:
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            parsed = default
    return max(minimum, min(parsed, maximum))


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
