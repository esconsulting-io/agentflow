"""Canonical runtime scope partition helpers."""

from __future__ import annotations

from framework.context.tool_context import get_auth_principal


def current_runtime_scope_partition() -> str | None:
    """Return the partition when this signed session was minted after atomic activation."""
    principal = get_auth_principal()
    if principal is None or principal.token_use != "runtime_session":
        return None
    if principal.token_claims.get("scope_partition_enforced") is not True:
        return None
    value = principal.token_claims.get("scope_partition")
    if not isinstance(value, str) or not value or value != value.strip():
        raise RuntimeError("Authenticated runtime principal is missing its canonical scope partition.")
    return value
