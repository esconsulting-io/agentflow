"""Strict JSON identity helpers for reviewed artifact snapshots."""

from __future__ import annotations

import hashlib
import json
from typing import Any


def canonical_json_bytes(value: Any) -> bytes:
    """Serialize one JSON value without type-coercing equality semantics."""
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def json_values_equal(left: Any, right: Any) -> bool:
    """Compare JSON values exactly, including boolean/number distinctions."""
    return canonical_json_bytes(left) == canonical_json_bytes(right)


def canonical_json_hash(value: Any) -> str:
    """Return the SHA-256 hash of one canonical JSON value."""
    return hashlib.sha256(canonical_json_bytes(value)).hexdigest()


__all__ = ["canonical_json_bytes", "canonical_json_hash", "json_values_equal"]
