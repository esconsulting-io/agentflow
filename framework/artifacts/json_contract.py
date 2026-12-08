"""The codebase's single canonical JSON byte form.

Several subsystems need "the same value must produce the same bytes": reviewed
artifact snapshots compare identity, the token-count memo keys a cache by
content, and the LLM request-snapshot service hashes and stores what was sent.
They all want the same four encoder settings -- sorted keys, no incidental
whitespace, no ASCII escaping, UTF-8 -- so they share one definition here
rather than each repeating the `json.dumps` call and drifting a setting.

Two contract decisions, both deliberate:

**NaN and Infinity always raise, in every mode.** They are not JSON; Python's
encoder emits the bare tokens ``NaN`` / ``Infinity``, which no strict JSON
reader accepts. A payload carrying one could not be sent to a provider or
stored as JSONB either, so failing here surfaces the bug at the point it can
still be attributed instead of writing an unreadable row.

**Values JSON cannot encode raise by default, and coerce only on request.**
Artifact identity must not coerce: two different values that both stringify to
``"2026-08-23"`` are not the same artifact, so silently rendering them
identically would make the comparison lie. The digesting callers face the
opposite case -- a stray ``datetime`` or ``Enum`` inside a message dict is
incidental to what they are fingerprinting, and refusing to hash it would break
a request path over a value that is about to be serialized anyway. Those
callers pass ``coerce_unserializable=True``, which renders such values with
``str``. Structure JSON genuinely cannot express (a cycle) still raises in both
modes.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any


def canonical_json_bytes(value: Any, *, coerce_unserializable: bool = False) -> bytes:
    """Serialize one JSON value to canonical UTF-8 bytes.

    ``coerce_unserializable=True`` renders values the JSON encoder does not
    know (``datetime``, ``Enum``) through ``str`` instead of raising; see the
    module docstring for when that is the right contract.
    """
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
        default=str if coerce_unserializable else None,
    ).encode("utf-8")


def json_values_equal(left: Any, right: Any) -> bool:
    """Compare JSON values exactly, including boolean/number distinctions."""
    return canonical_json_bytes(left) == canonical_json_bytes(right)


def canonical_json_hash(value: Any, *, coerce_unserializable: bool = False) -> str:
    """Return the SHA-256 hex digest of one canonical JSON value."""
    return hashlib.sha256(canonical_json_bytes(value, coerce_unserializable=coerce_unserializable)).hexdigest()


def sorted_json_sha256(value: Any) -> str:
    """SHA-256 hex digest of ``json.dumps(value, sort_keys=True, separators=(",", ":"))``.

    Unlike ``canonical_json_hash`` it escapes non-ASCII text and accepts NaN, so it is not interchangeable with it:
    digests already stored (evaluation fingerprints, lab comparison receipts) were computed this way.
    """
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def reject_non_json_constant(_: str) -> None:
    """``json.loads(..., parse_constant=...)`` hook: ``NaN`` and ``Infinity`` are not JSON."""
    raise ValueError


__all__ = [
    "canonical_json_bytes",
    "canonical_json_hash",
    "json_values_equal",
    "reject_non_json_constant",
    "sorted_json_sha256",
]
