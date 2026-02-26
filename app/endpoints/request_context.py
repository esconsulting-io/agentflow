"""Shared endpoint helpers for request-scoped execution context."""

from fastapi.security import HTTPAuthorizationCredentials

from framework.context.tool_context import set_full_context
from framework.middleware.auth0_middleware import Auth0User


def set_request_tool_context(
    *,
    current_user: Auth0User,
    credentials: HTTPAuthorizationCredentials | None,
) -> None:
    """Set bearer/tenant/user context for downstream tools and services."""
    set_full_context(
        bearer_token=(credentials.credentials if credentials else None),
        tenant_id=current_user.tenant_name,
        user_id=current_user.auth0_user_id,
    )
