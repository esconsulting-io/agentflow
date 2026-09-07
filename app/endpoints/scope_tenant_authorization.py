"""Bind validated external scope ancestry to the authenticated tenant."""

from fastapi import HTTPException

from config import settings as config_settings
from framework.plugins.contracts import AuthPrincipal, PluginProviderUnavailableError, ScopeRef
from framework.plugins.registry import (
    DEFAULT_PROVIDER_ID,
    NOOP_PROVIDER_ID,
    PluginProviderNotFoundError,
    plugin_registry,
)


async def require_scope_tenant_mapping(*, principal: AuthPrincipal, path: tuple[ScopeRef, ...]) -> None:
    """Require one provider-owned root mapping before accessing scoped tenant state."""
    provider_id = config_settings.AGENTFLOW_TENANT_MAPPING_PROVIDER.strip()
    if provider_id in {DEFAULT_PROVIDER_ID, NOOP_PROVIDER_ID}:
        # Installations without external tenant mapping retain tenant-local scopes.
        return
    if not path or path[0].provider != provider_id:
        raise HTTPException(status_code=403, detail="Selected scope is not mapped to the authenticated tenant.")
    try:
        provider = plugin_registry.get_tenant_mapping_provider(provider_id)
        mapping = await provider.resolve_tenant_mapping(principal=principal, scope=path[0])
    except (PluginProviderNotFoundError, PluginProviderUnavailableError) as exc:
        raise HTTPException(status_code=503, detail="Scope tenant mapping is temporarily unavailable.") from exc
    except (TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=403, detail="Selected scope is not mapped to the authenticated tenant."
        ) from exc
    if mapping is None or mapping.tenant_name != principal.tenant_name:
        raise HTTPException(status_code=403, detail="Selected scope is not mapped to the authenticated tenant.")
