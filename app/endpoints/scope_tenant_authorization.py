"""Bind validated external scope ancestry to the authenticated tenant."""

from fastapi import HTTPException

from framework.plugins.contracts import AuthPrincipal, PluginProviderUnavailableError, ScopeRef
from framework.plugins.registry import (
    PluginProviderNotFoundError,
)
from framework.services.scope_tenant_authorization import require_scope_tenant_mapping as require_tenant_mapping


async def require_scope_tenant_mapping(*, principal: AuthPrincipal, path: tuple[ScopeRef, ...]) -> None:
    """Require one provider-owned root mapping before accessing scoped tenant state."""
    try:
        await require_tenant_mapping(principal=principal, path=path)
    except (PluginProviderNotFoundError, PluginProviderUnavailableError) as exc:
        raise HTTPException(status_code=503, detail="Scope tenant mapping is temporarily unavailable.") from exc
    except PermissionError as exc:
        raise HTTPException(
            status_code=403, detail="Selected scope is not mapped to the authenticated tenant."
        ) from exc
