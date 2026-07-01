"""Shared endpoint helpers for request-scoped execution context."""

from fastapi.security import HTTPAuthorizationCredentials

from app.endpoints.principal_guards import is_tenant_admin_principal
from app.middleware.auth0_middleware import Auth0User
from framework.context.tool_context import AuthPrincipal, set_full_context
from framework.database.connection import set_current_tenant


async def resolve_request_tool_context_admin(current_user: Auth0User) -> bool:
    """Resolve the tenant-admin flag for the current principal."""
    return await is_tenant_admin_principal(
        current_user,
        detail="Tenant admin permission required for this operation.",
    )


def set_resolved_request_tool_context(
    *,
    current_user: Auth0User,
    credentials: HTTPAuthorizationCredentials | None,
    is_tenant_admin: bool,
) -> None:
    """Set bearer/tenant/user context for downstream tools and services."""
    principal_type = getattr(current_user, "principal_type", "user")
    tenant_name = current_user.tenant_name
    user_id = current_user.auth0_user_id
    token_claims = getattr(current_user, "token_claims", {}) or {}
    token_scopes = getattr(current_user, "token_scopes", []) or []

    set_current_tenant(tenant_name)
    bearer_token = None if principal_type == "machine" else (credentials.credentials if credentials else None)
    set_full_context(
        bearer_token=bearer_token,
        tenant_id=tenant_name,
        user_id=user_id,
        is_tenant_admin=is_tenant_admin,
        auth_principal=AuthPrincipal(
            principal_type=principal_type,
            subject=getattr(current_user, "token_subject", None) or user_id,
            user_id=user_id,
            client_id=getattr(current_user, "auth0_client_id", None),
            tenant_id=tenant_name,
            account_id=getattr(current_user, "account_id", None),
            authorized_account_id=getattr(current_user, "authorized_account_id", None),
            parent_account_id=getattr(current_user, "parent_account_id", None),
            root_account_id=getattr(current_user, "root_account_id", None),
            account_type=getattr(current_user, "account_type", None),
            role=getattr(current_user, "role", None),
            scopes=tuple(token_scopes),
            token_use=getattr(current_user, "token_use", None),
            deployment_env=getattr(current_user, "deployment_env", None),
            runtime_context=dict(getattr(current_user, "runtime_context", {}) or {}),
            raw_token=bearer_token,
            claims=dict(token_claims),
        ),
    )


async def set_request_tool_context(
    *,
    current_user: Auth0User,
    credentials: HTTPAuthorizationCredentials | None,
) -> None:
    """Set bearer/tenant/user context for downstream tools and services."""
    is_tenant_admin = await resolve_request_tool_context_admin(current_user)
    set_resolved_request_tool_context(
        current_user=current_user,
        credentials=credentials,
        is_tenant_admin=is_tenant_admin,
    )
