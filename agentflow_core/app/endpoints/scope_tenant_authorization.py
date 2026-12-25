"""Bind validated external scope ancestry to the authenticated tenant."""

from agentflow_core.app.api_errors import ApiError
from agentflow_core.error_codes import ErrorCode
from agentflow_core.plugins.contracts import AuthPrincipal, PluginProviderUnavailableError, ScopeRef
from agentflow_core.plugins.registry import (
    PluginProviderNotFoundError,
)
from agentflow_core.scoping.scope_tenant_authorization import require_scope_tenant_mapping as require_tenant_mapping


async def require_scope_tenant_mapping(*, principal: AuthPrincipal, path: tuple[ScopeRef, ...]) -> None:
    """Require one provider-owned root mapping before accessing scoped tenant state."""
    try:
        await require_tenant_mapping(principal=principal, path=path)
    except (PluginProviderNotFoundError, PluginProviderUnavailableError) as exc:
        raise ApiError(
            503, ErrorCode.TENANT_MAPPER_UNAVAILABLE, "Scope tenant mapping is temporarily unavailable."
        ) from exc
    except PermissionError as exc:
        raise ApiError(
            403, ErrorCode.SCOPE_TENANT_MISMATCH, "Selected scope is not mapped to the authenticated tenant."
        ) from exc
