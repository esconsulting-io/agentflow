"""Adapt the canonical authenticated identity to the public plugin contract."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from framework.identity.principal import AuthenticatedPrincipal
from framework.plugins.contracts import AuthPrincipal


def to_plugin_auth_principal(
    current_principal: AuthenticatedPrincipal,
    *,
    extra_metadata: Mapping[str, Any] | None = None,
) -> AuthPrincipal:
    """Expose verified identity fields to plugins without credentials or runtime snapshots."""

    principal_type = current_principal.principal_type
    if principal_type == "system":
        raise ValueError("system principals cannot be exposed to installation plugins")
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


__all__ = ["to_plugin_auth_principal"]
