"""Authenticated tenant routing for OAuth callbacks; family keys and payload layouts stay explicit."""

import base64
from collections.abc import Callable
import hashlib
import hmac

from agentflow_core.database.connection import validate_tenant_name


def base64url_encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def derive_signing_key(secret: bytes, *, purpose: bytes, tenant: str) -> bytes:
    return hmac.new(secret, purpose + tenant.encode("utf-8"), hashlib.sha256).digest()


def _signature(unsigned: str, key: bytes) -> str:
    return base64url_encode(hmac.new(key, unsigned.encode("utf-8"), hashlib.sha256).digest())


def sign_state(parts: tuple[str, ...], *, key: bytes) -> str:
    unsigned = ".".join(parts)
    return f"{unsigned}.{_signature(unsigned, key)}"


def verify_state(state: str, *, key_for_tenant: Callable[[str], bytes], component_count: int) -> tuple[str, ...] | None:
    if not isinstance(state, str):
        return None
    parts = state.split(".")
    if len(parts) != component_count + 1 or not all(parts):
        return None
    try:
        if validate_tenant_name(parts[0]) != parts[0]:
            return None
    except ValueError:
        return None
    unsigned_parts = tuple(parts[:-1])
    expected = _signature(".".join(unsigned_parts), key_for_tenant(parts[0]))
    return unsigned_parts if hmac.compare_digest(parts[-1].encode("utf-8"), expected.encode("ascii")) else None
