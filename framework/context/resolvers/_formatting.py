"""Formatting helpers shared by entity resolvers."""

from __future__ import annotations

from html import escape
from typing import Any


def xml_attr(value: Any) -> str:
    """Escape model-visible XML-like attributes."""
    return escape(str(value or "").replace("\n", " ").strip(), quote=True)
