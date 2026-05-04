"""Shared endpoint helpers for request-scoped execution context."""

from fastapi.security import HTTPAuthorizationCredentials

from app.endpoints.principal_guards import is_tenant_admin_principal
from app.middleware.auth0_middleware import Auth0User
from framework.context.tool_context import set_full_context
from framework.database.connection import set_current_tenant


def _is_tenant_admin(current_user: Auth0User) -> bool:
    return is_tenant_admin_principal(current_user, detail="Tenant admin scope required for this operation.")


def set_request_tool_context(
    *,
    current_user: Auth0User,
    credentials: HTTPAuthorizationCredentials | None,
) -> None:
    """Set bearer/tenant/user context for downstream tools and services."""
    set_current_tenant(current_user.tenant_name)
    bearer_token = (
        None if current_user.principal_type == "machine" else (credentials.credentials if credentials else None)
    )
    set_full_context(
        bearer_token=bearer_token,
        tenant_id=current_user.tenant_name,
        user_id=current_user.auth0_user_id,
        is_tenant_admin=_is_tenant_admin(current_user),
    )
