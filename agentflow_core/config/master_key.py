"""The platform master key, ``ENCRYPTION_KEY`` (rulebook CFG-3).

``ENCRYPTION_KEY`` is 64 hex characters (32 bytes). ``Settings.ENCRYPTION_KEY`` validates it at startup whenever it is
set, and production-like environments require it. Code that encrypts with it calls :func:`master_key_bytes`, the one
reader: it reads the variable at call time, so a process (or a test) that sets it later is honoured, and it never
returns a malformed key.

This module is a leaf: it imports only the standard library.
"""

from __future__ import annotations

import binascii
import os

ENCRYPTION_KEY_NAME = "ENCRYPTION_KEY"


def parse_master_key(raw: str) -> bytes:
    """Decode a 64-hex-character master key, or raise ``ValueError`` naming what is wrong."""
    try:
        key = bytes.fromhex(raw)
    except (ValueError, binascii.Error) as exc:
        raise ValueError(f"{ENCRYPTION_KEY_NAME} must be a valid hex string: {exc}") from exc
    if len(key) != 32:
        raise ValueError(f"{ENCRYPTION_KEY_NAME} must be 32 bytes (64 hex characters)")
    return key


def master_key_bytes() -> bytes:
    """The 32-byte platform master key; raises ``ValueError`` when ``ENCRYPTION_KEY`` is unset or malformed."""
    raw = os.environ.get(ENCRYPTION_KEY_NAME)
    if not raw:
        raise ValueError(f"{ENCRYPTION_KEY_NAME} environment variable not set")
    return parse_master_key(raw)
