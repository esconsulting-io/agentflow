"""Deterministic UTF-8 JSON for storage, hashing and exact value comparisons."""

from collections.abc import Callable
import json
from typing import Any


def canonical_json_bytes(value: Any, *, default: Callable[[Any], Any] | None = None) -> bytes:
    """Reject unsupported values unless the caller explicitly supplies a converter."""
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
        default=default,
    ).encode("utf-8")
