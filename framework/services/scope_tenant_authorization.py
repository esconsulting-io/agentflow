"""Require validated directory ancestry to remain mapped to the authenticated tenant."""

from config import settings as config_settings
from framework.plugins.contracts import AuthPrincipal, ScopeRef
from framework.plugins.registry import DEFAULT_PROVIDER_ID, NOOP_PROVIDER_ID, plugin_registry


async def require_scope_tenant_mapping(*, principal: AuthPrincipal, path: tuple[ScopeRef, ...]) -> None:
    provider_id = config_settings.AGENTFLOW_TENANT_MAPPING_PROVIDER.strip()
    if provider_id in {DEFAULT_PROVIDER_ID, NOOP_PROVIDER_ID}:
        # Preserve the existing explicit tenant-local installation policy.
        return
    if not path or path[0].provider != provider_id:
        raise PermissionError("Selected scope is not mapped to the authenticated tenant.")
    provider = plugin_registry.get_tenant_mapping_provider(provider_id)
    try:
        mapping = await provider.resolve_tenant_mapping(principal=principal, scope=path[0])
    except (TypeError, ValueError) as exc:
        raise PermissionError("Selected scope is not mapped to the authenticated tenant.") from exc
    if mapping is None or mapping.tenant_name != principal.tenant_name:
        raise PermissionError("Selected scope is not mapped to the authenticated tenant.")
