"""
Tool Execution Context Management

Provides context variables for passing bearer tokens and tenant information
through the execution stack to tools that need user authentication.

Uses Python's contextvars for thread-safe, async-safe context propagation.
"""

from contextvars import ContextVar
from typing import Any

# Context vars for request-scoped data (thread-safe and async-safe)
current_bearer_token: ContextVar[str | None] = ContextVar("current_bearer_token", default=None)
current_tenant_id: ContextVar[str | None] = ContextVar("current_tenant_id", default=None)
current_user_id: ContextVar[str | None] = ContextVar("current_user_id", default=None)
current_agent_id: ContextVar[str | None] = ContextVar("current_agent_id", default=None)
current_request_cache: ContextVar[dict[str, Any] | None] = ContextVar("current_request_cache", default=None)
current_personalization: ContextVar[dict[str, Any] | None] = ContextVar("current_personalization", default=None)


def _normalize_optional_context_value(value: str | None, field_name: str) -> str | None:
    """Normalize optional context string values and reject invalid types."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string when provided")

    normalized = value.strip()
    if not normalized:
        raise ValueError(f"{field_name} cannot be empty when provided")
    return normalized


def _normalize_required_context_value(value: str | None, field_name: str) -> str:
    """Normalize required context values and reject missing/blank entries."""
    if value is None:
        raise ValueError(f"{field_name} is required")
    normalized = _normalize_optional_context_value(value, field_name)
    if normalized is None:
        raise ValueError(f"{field_name} is required")
    return normalized


def set_bearer_token(token: str | None) -> None:
    """
    Set bearer token for current execution context.

    Args:
        token: Auth0 access token to use for tool authentication
    """
    current_bearer_token.set(_normalize_optional_context_value(token, "bearer_token"))


def get_bearer_token() -> str | None:
    """
    Get bearer token from current execution context.

    Returns:
        Bearer token if set, None otherwise

    Usage in tools:
        from framework.context.tool_context import get_bearer_token

        bearer_token = get_bearer_token()
        if bearer_token:
            # Use for authenticated API calls
            client.execute(query, bearer_token_override=bearer_token)
    """
    return current_bearer_token.get()


def set_tenant_context(tenant_id: str, user_id: str | None) -> None:
    """
    Set tenant and user IDs for current execution context.

    Args:
        tenant_id: Tenant UUID
        user_id: User UUID or None
    """
    if not isinstance(tenant_id, str):
        raise ValueError("tenant_id must be a string")
    normalized_tenant_id = tenant_id.strip()
    if not normalized_tenant_id:
        raise ValueError("tenant_id cannot be empty")

    current_tenant_id.set(normalized_tenant_id)
    current_user_id.set(_normalize_optional_context_value(user_id, "user_id"))


def get_tenant_context() -> tuple[str | None, str | None]:
    """
    Get tenant and user IDs from current execution context.

    Returns:
        Tuple of (tenant_id, user_id) - either or both may be None

    Usage in tools:
        from framework.context.tool_context import get_tenant_context

        tenant_id, user_id = get_tenant_context()
        # Use for tenant-scoped operations
    """
    return (current_tenant_id.get(), current_user_id.get())


def get_tenant_id() -> str | None:
    """Get only the tenant ID from context."""
    return current_tenant_id.get()


def get_user_id() -> str | None:
    """Get only the user ID from context."""
    return current_user_id.get()


def set_agent_id(agent_id: str | None) -> None:
    """
    Set agent ID for current execution context.

    Args:
        agent_id: Agent UUID for KB access filtering
    """
    current_agent_id.set(_normalize_optional_context_value(agent_id, "agent_id"))


def get_agent_id() -> str | None:
    """
    Get agent ID from current execution context.

    Returns:
        Agent ID if set, None otherwise

    Usage in tools:
        from framework.context.tool_context import get_agent_id

        agent_id = get_agent_id()
        if agent_id:
            # Use for agent-scoped KB filtering
            available_kbs = await get_agent_kb_ids(agent_id)
    """
    return current_agent_id.get()


def ensure_request_cache() -> dict[str, Any]:
    """
    Get the mutable request cache for the current execution context.

    The cache is created once per request/task root and then inherited by child
    tool tasks so tools can share request-scoped state safely.
    """
    cache = current_request_cache.get()
    if cache is None:
        cache = {}
        current_request_cache.set(cache)
    return cache


_REQUEST_CACHE_KB_IDS_KEY = "scoped_knowledge_base_ids"


def set_scoped_kb_ids(kb_ids: list[str]) -> None:
    """Set run-scoped KB allowlist. The retrieval tool will intersect these with agent/public KB access rules."""
    cache = ensure_request_cache()
    cache[_REQUEST_CACHE_KB_IDS_KEY] = list(kb_ids)


def get_scoped_kb_ids() -> list[str] | None:
    """Get the run-scoped KB allowlist, or None if not set."""
    cache = current_request_cache.get()
    if cache is None:
        return None
    ids = cache.get(_REQUEST_CACHE_KB_IDS_KEY)
    return list(ids) if isinstance(ids, list) else None


def set_personalization(data: dict[str, Any] | None) -> None:
    """Set personalization data for the current request."""
    current_personalization.set(data)


def get_personalization() -> dict[str, Any] | None:
    """Get personalization data from the current request context."""
    return current_personalization.get()


def clear_context() -> None:
    """Clear all context variables (useful for testing)."""
    current_bearer_token.set(None)
    current_tenant_id.set(None)
    current_user_id.set(None)
    current_agent_id.set(None)
    current_request_cache.set(None)
    current_personalization.set(None)


def set_full_context(
    bearer_token: str | None,
    tenant_id: str | None,
    user_id: str | None,
    agent_id: str | None = None,
) -> None:
    """
    Set all context variables at once (convenience method).

    Args:
        bearer_token: Auth0 access token
        tenant_id: Tenant UUID
        user_id: User UUID
        agent_id: Agent UUID (optional, for KB access filtering)
    """
    normalized_tenant_id = _normalize_required_context_value(tenant_id, "tenant_id")
    normalized_user_id = _normalize_required_context_value(user_id, "user_id")
    normalized_agent_id = _normalize_optional_context_value(agent_id, "agent_id")

    set_bearer_token(bearer_token)
    current_tenant_id.set(normalized_tenant_id)
    current_user_id.set(normalized_user_id)
    current_agent_id.set(normalized_agent_id)
