"""Canonical JSON primitives shared by immutable billing evidence."""

from __future__ import annotations

from collections.abc import Mapping as MappingABC, Sequence
import hashlib
import json
from typing import Any, Mapping


def _reject_non_string_mapping_keys(value: object, *, path: str = "$", active: set[int] | None = None) -> None:
    """Reject keys that JSON would silently coerce to strings before hashing."""
    value_type = type(value)
    # Most of a price/usage receipt consists of scalar leaves. They cannot
    # contain mapping keys; avoid two ABC traversals and a set allocation per
    # leaf while preserving the general Mapping/Sequence contract below.
    if value_type in (str, int, float, bool, type(None), bytes, bytearray):
        return
    if active is None:
        active = set()
    if isinstance(value, (dict, MappingABC)):
        identity = id(value)
        if identity in active:
            return
        active.add(identity)
        try:
            for key, item in value.items():
                if type(key) is not str:
                    raise TypeError(f"canonical JSON mapping keys must be strings at {path}")
                _reject_non_string_mapping_keys(item, path=f"{path}.{key}", active=active)
        finally:
            active.remove(identity)
    elif isinstance(value, (list, tuple)) or (
        isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray))
    ):
        identity = id(value)
        if identity in active:
            return
        active.add(identity)
        try:
            for index, item in enumerate(value):
                _reject_non_string_mapping_keys(item, path=f"{path}[{index}]", active=active)
        finally:
            active.remove(identity)


def canonical_json_digest(payload: Mapping[str, Any]) -> str:
    validate_canonical_json_keys(payload)
    encoded = json.dumps(
        payload,
        allow_nan=False,
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def validate_canonical_json_keys(payload: Mapping[str, Any]) -> None:
    """Reject mapping keys that JSON encoding would silently rewrite."""

    _reject_non_string_mapping_keys(payload)


__all__ = ["canonical_json_digest", "validate_canonical_json_keys"]
