"""Shared endpoint helpers for request-scoped execution context."""

from fastapi.security import HTTPAuthorizationCredentials

from app.endpoints.principal_guards import is_tenant_admin_principal
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.context.tool_context import set_full_context
from framework.database.connection import set_current_tenant


async def resolve_request_tool_context_admin(current_user: AuthenticatedPrincipal) -> bool:
    """Resolve the tenant-admin flag for the current principal."""
    return await is_tenant_admin_principal(
        current_user,
        detail="Tenant admin permission required for this operation.",
    )


def set_resolved_request_tool_context(
    *,
    current_user: AuthenticatedPrincipal,
    credentials: HTTPAuthorizationCredentials | None,
    is_tenant_admin: bool,
) -> None:
    """Set bearer/tenant/user context for downstream tools and services."""
    principal_type = getattr(current_user, "principal_type", "user")
    tenant_name = current_user.tenant_name
    user_id = current_user.user_id
    set_current_tenant(tenant_name)
    bearer_token = (
        None
        if principal_type == "machine" or current_user.delegated_actor is not None
        else (credentials.credentials if credentials else None)
    )
    set_full_context(
        bearer_token=bearer_token,
        tenant_id=tenant_name,
        user_id=user_id,
        is_tenant_admin=is_tenant_admin,
        auth_principal=current_user,
    )


async def set_request_tool_context(
    *,
    current_user: AuthenticatedPrincipal,
    credentials: HTTPAuthorizationCredentials | None,
) -> None:
    """Set bearer/tenant/user context for downstream tools and services."""
    is_tenant_admin = await resolve_request_tool_context_admin(current_user)
    set_resolved_request_tool_context(
        current_user=current_user,
        credentials=credentials,
        is_tenant_admin=is_tenant_admin,
    )
