"""Adapt the canonical authenticated identity to the public plugin contract."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Any

from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.plugins.contracts import AuthPrincipal, PrincipalType
from agentflow_core.utils.principal_ref import PrincipalKind

#: Plugin principal type for each principal kind a plugin may see. System principals have none.
_PLUGIN_PRINCIPAL_TYPES: Mapping[PrincipalKind, PrincipalType] = MappingProxyType(
    {"human": "user", "service": "machine"}
)
#: Principal kind each plugin principal type identifies.
_PRINCIPAL_KINDS: Mapping[PrincipalType, PrincipalKind] = MappingProxyType(
    {"user": "human", "admin": "human", "machine": "service", "service": "service"}
)


def plugin_principal_type(kind: PrincipalKind) -> PrincipalType:
    """Return the plugin-contract principal type for a principal kind.

    Runtime session snapshots, admin audit events, and budget actor subjects store this vocabulary.
    """
    plugin_type = _PLUGIN_PRINCIPAL_TYPES.get(kind)
    if plugin_type is None:
        raise ValueError(f"{kind} principals cannot be exposed to installation plugins")
    return plugin_type


def principal_kind_from_plugin_type(principal_type: PrincipalType) -> PrincipalKind:
    """Return the principal kind a plugin-contract principal type identifies; unknown types raise ``KeyError``."""
    return _PRINCIPAL_KINDS[principal_type]


def to_plugin_auth_principal(
    current_principal: AuthenticatedPrincipal,
    *,
    extra_metadata: Mapping[str, Any] | None = None,
) -> AuthPrincipal:
    """Expose verified identity fields to plugins without credentials or runtime snapshots."""

    principal_type = plugin_principal_type(current_principal.principal_kind)
    metadata = {
        "auth0_client_id": current_principal.auth0_client_id,
        "account_id": current_principal.account_id,
        "authorized_account_id": current_principal.authorized_account_id,
        "parent_account_id": current_principal.parent_account_id,
        "root_account_id": current_principal.root_account_id,
        "account_type": current_principal.account_type,
        "role": current_principal.role,
        "deployment_env": current_principal.deployment_env,
        "credential_identity": (
            current_principal.credential_identity.model_dump(mode="json", exclude_computed_fields=True)
            if current_principal.credential_identity is not None
            else None
        ),
    }
    metadata.update({key: value for key, value in (extra_metadata or {}).items() if value is not None})
    return AuthPrincipal(
        provider=current_principal.identity.provider,
        issuer=current_principal.identity.issuer,
        subject=current_principal.identity.subject,
        principal_type=principal_type,
        tenant_name=current_principal.tenant_name,
        tenant_id=current_principal.tenant_name,
        user_id=current_principal.user_id,
        email=current_principal.email,
        display_name=current_principal.name,
        scopes=tuple(current_principal.token_scopes or []),
        claims=dict(current_principal.token_claims or {}),
        metadata=metadata,
    )


__all__ = ["plugin_principal_type", "principal_kind_from_plugin_type", "to_plugin_auth_principal"]
