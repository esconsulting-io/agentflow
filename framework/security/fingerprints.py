"""Stable non-reversible fingerprints for credential metadata."""

from __future__ import annotations

import hashlib

_CREDENTIAL_FINGERPRINT_CONTEXT = b"agentflow-credential-fingerprint-v1"
_CREDENTIAL_FINGERPRINT_ITERATIONS = 100_000


def credential_fingerprint(value: str) -> str:
    """Return a deterministic fingerprint for equality checks, not password verification."""
    return hashlib.pbkdf2_hmac(
        "sha256",
        value.encode("utf-8"),
        _CREDENTIAL_FINGERPRINT_CONTEXT,
        _CREDENTIAL_FINGERPRINT_ITERATIONS,
    ).hex()
