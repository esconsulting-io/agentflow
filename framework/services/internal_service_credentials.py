"""Credential lookup shared by internal service-authenticated execution paths."""

from __future__ import annotations

import os


def get_internal_api_token() -> str:
    """Resolve the internal service token without exposing its value."""
    return (os.getenv("INTERNAL_API_TOKEN") or "").strip()


__all__ = ["get_internal_api_token"]
