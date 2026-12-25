"""Stable non-reversible fingerprints for credential metadata.

PBKDF2 is deliberately slow, and request paths derive the same fingerprint on
every credential resolution. Each process memoizes results in a bounded LRU
keyed by the SHA-256 digest of the input, so the raw secret is never retained
as a cache key.
"""

from __future__ import annotations

from collections import OrderedDict
import hashlib
import threading

_CREDENTIAL_FINGERPRINT_CONTEXT = b"agentflow-credential-fingerprint-v1"
_CREDENTIAL_FINGERPRINT_ITERATIONS = 100_000
_CREDENTIAL_FINGERPRINT_CACHE_MAX_ENTRIES = 1024

# allow[ASYNC-3/module-global-state:locked-bounded-cache]: _fingerprint_cache_lock; capped at 1024
_fingerprint_cache: OrderedDict[bytes, str] = OrderedDict()
_fingerprint_cache_lock = threading.Lock()


def credential_fingerprint(value: str) -> str:
    """Return a deterministic fingerprint for equality checks, not password verification."""
    encoded = value.encode("utf-8")
    cache_key = hashlib.sha256(encoded).digest()
    with _fingerprint_cache_lock:
        cached = _fingerprint_cache.get(cache_key)
        if cached is not None:
            _fingerprint_cache.move_to_end(cache_key)
            return cached
    fingerprint = hashlib.pbkdf2_hmac(
        "sha256",
        encoded,
        _CREDENTIAL_FINGERPRINT_CONTEXT,
        _CREDENTIAL_FINGERPRINT_ITERATIONS,
    ).hex()
    with _fingerprint_cache_lock:
        _fingerprint_cache[cache_key] = fingerprint
        _fingerprint_cache.move_to_end(cache_key)
        if len(_fingerprint_cache) > _CREDENTIAL_FINGERPRINT_CACHE_MAX_ENTRIES:
            _fingerprint_cache.popitem(last=False)
    return fingerprint
