"""Narrow an optional value that an internal invariant guarantees is set.

A ``None`` here is a broken invariant (a programming or data-integrity error), never a user error, so it raises a
plain ``ValueError`` that surfaces as a 500 rather than a client-facing API error.
"""

from __future__ import annotations

from typing import TypeVar

_T = TypeVar("_T")


def present(value: _T | None, invariant: str) -> _T:
    """``value``, which ``invariant`` (a short statement of why it is set) guarantees is not ``None``."""
    if value is None:
        raise ValueError(f"Missing value where {invariant}")
    return value
