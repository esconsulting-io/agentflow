"""Require validated directory ancestry to remain mapped to the authenticated tenant."""

from agentflow_core.config.settings import settings as config_settings
from agentflow_core.plugins.contracts import AuthPrincipal, ScopeRef
from agentflow_core.plugins.registry import is_builtin_provider, plugin_registry


async def require_scope_tenant_mapping(*, principal: AuthPrincipal, path: tuple[ScopeRef, ...]) -> None:
    provider_id = config_settings.AGENTFLOW_TENANT_MAPPING_PROVIDER.strip()
    if is_builtin_provider(provider_id):
        # The built-in mapper keeps every scope inside the authenticated tenant.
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
