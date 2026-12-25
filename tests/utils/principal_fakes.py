"""Principal doubles for tests: typed code reads principal fields as attributes, never through ``getattr``."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.utils.principal_ref import PrincipalRef


def principal_namespace(**fields: Any) -> SimpleNamespace:
    """A duck-typed principal with every ``AuthenticatedPrincipal`` field at its default, overridden by ``fields``."""
    defaults: dict[str, Any] = {
        name: info.get_default(call_default_factory=True)
        for name, info in AuthenticatedPrincipal.model_fields.items()
        if not info.is_required()
    }
    values = {**defaults, **fields}
    values.setdefault("is_runtime_session", values.get("token_use") == "runtime_session")
    values.setdefault("is_internal_proxy", values.get("token_use") == "internal_proxy")
    values.setdefault("is_machine", False)
    return SimpleNamespace(**values)


def human_principal(*, subject: str = "user-1", tenant_name: str = "tenant-a", **fields: Any) -> AuthenticatedPrincipal:
    """A real human ``AuthenticatedPrincipal``; its ``user_id`` is the canonical id of ``subject``."""
    return AuthenticatedPrincipal(
        identity=PrincipalRef(provider="test", issuer="https://issuer.example", subject=subject, kind="human"),
        tenant_name=tenant_name,
        **fields,
    )
