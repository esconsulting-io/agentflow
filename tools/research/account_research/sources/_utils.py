"""Shared helpers for account-research source integrations."""

from __future__ import annotations

import re
from urllib.parse import urlparse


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
