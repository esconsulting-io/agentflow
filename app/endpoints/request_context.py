"""Shared endpoint helpers for request-scoped execution context."""

from fastapi.security import HTTPAuthorizationCredentials

from app.middleware.auth0_middleware import Auth0User
from framework.context.tool_context import set_full_context


def set_request_tool_context(
    *,
    current_user: Auth0User,
    credentials: HTTPAuthorizationCredentials | None,
) -> None:
    """Set bearer/tenant/user context for downstream tools and services."""
    bearer_token = (
        None if current_user.principal_type == "machine" else (credentials.credentials if credentials else None)
    )
    set_full_context(
        bearer_token=bearer_token,
        tenant_id=current_user.tenant_name,
        user_id=current_user.auth0_user_id,
    )
