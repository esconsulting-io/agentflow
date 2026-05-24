"""Shared exact-contract validators for research tools."""

from __future__ import annotations

from math import isfinite
import re
from typing import Annotated, Any

from pydantic import Field

from framework.utils.validation import require_int_range

__all__ = ["ResearchDomain", "require_domain", "require_float_range", "require_int_range"]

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
    if not isinstance(value, str) or not value:
        raise ValueError(f"{field_name} must be a domain name")
    if value != value.strip():
        raise ValueError(f"{field_name} must not contain surrounding whitespace")

    domain = value.lower()
    if "://" in domain or "/" in domain or "@" in domain or ":" in domain or not _DOMAIN_RE.fullmatch(domain):
        raise ValueError(f"{field_name} must be a bare domain like example.com")
    return domain


def require_float_range(value: Any, *, minimum: float, maximum: float, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a number")
    parsed = float(value)
    if not isfinite(parsed) or not minimum <= parsed <= maximum:
        raise ValueError(f"{field_name} must be between {minimum:g} and {maximum:g}")
    return parsed
