"""
User context loading for prompt variable resolution.

This module provides user information for use in agent prompts,
pulled from Auth0 (per-request) when available.
"""

from framework.context.models import UserContext
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


async def load_user_context(user_id: str | None = None) -> UserContext:
    """
    Load user context from Auth0 (preferred).

    Args:
        user_id: User ID (currently unused; identity is derived from request bearer token)

    Returns:
        UserContext from Auth0 /userinfo. No fallbacks.

    Note:
        This function uses the request-scoped bearer token (if present) to call Auth0 /userinfo.
        If required claims are missing, this raises.
    """
    _ = user_id
    # Import here to avoid circular dependencies
    from framework.context.tool_context import get_bearer_token
    from framework.middleware.auth0_middleware import (
        get_user_info_from_auth0,
        parse_special_keys,
    )

    bearer = get_bearer_token()
    if not isinstance(bearer, str) or not bearer.strip():
        raise RuntimeError("Missing bearer token; cannot load Auth0 user context")

    user_info = await get_user_info_from_auth0(bearer)
    user_info = parse_special_keys(user_info)

    email = user_info.get("email")
    name = user_info.get("name")
    if not isinstance(email, str) or not email.strip():
        raise RuntimeError("Auth0 /userinfo missing required 'email'")

    return UserContext(
        name=name.strip() if isinstance(name, str) and name.strip() else None,
        role="User",
        email=email.strip(),
        title=None,
        department=None,
    )


def get_user_context_sync(user_id: str | None = None) -> UserContext:
    """
    Synchronous user context is not supported (no fallbacks).
    """
    _ = user_id
    raise RuntimeError("Synchronous user context is not supported; call load_user_context()")

