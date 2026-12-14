"""Deterministic UTF-8 JSON for storage, hashing and exact value comparisons."""

from collections.abc import Callable
import hashlib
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


def sorted_json_sha256(value: Any) -> str:
    """SHA-256 hex digest of ``json.dumps(value, sort_keys=True, separators=(",", ":"))``.

    Unlike a hash of canonical JSON it escapes non-ASCII text and accepts NaN, so it is not interchangeable with it:
    digests already stored (evaluation fingerprints, lab comparison receipts) were computed this way.
    """
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
