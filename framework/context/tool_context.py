"""
Tool Execution Context Management

Provides context variables for passing bearer tokens and tenant information
through the execution stack to tools that need user authentication.

Uses Python's contextvars for thread-safe, async-safe context propagation.
"""

from contextvars import ContextVar
from typing import Tuple

# Context vars for request-scoped data (thread-safe and async-safe)
current_bearer_token: ContextVar[str | None] = ContextVar('current_bearer_token', default=None)
current_tenant_id: ContextVar[str | None] = ContextVar('current_tenant_id', default=None)
current_user_id: ContextVar[str | None] = ContextVar('current_user_id', default=None)
current_agent_id: ContextVar[str | None] = ContextVar('current_agent_id', default=None)


def set_bearer_token(token: str | None) -> None:
    """
    Set bearer token for current execution context.
    
    Args:
        token: Auth0 access token to use for tool authentication
    """
    current_bearer_token.set(token)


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
    current_tenant_id.set(tenant_id)
    current_user_id.set(user_id)


def get_tenant_context() -> Tuple[str | None, str | None]:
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
    current_agent_id.set(agent_id)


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


def clear_context() -> None:
    """
    Clear all context variables (useful for testing).
    
    This resets bearer token, tenant ID, user ID, and agent ID to None.
    """
    current_bearer_token.set(None)
    current_tenant_id.set(None)
    current_user_id.set(None)
    current_agent_id.set(None)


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
    # Preserve None values (avoid empty-string tenant IDs which can look "present" downstream).
    set_bearer_token(bearer_token)
    current_tenant_id.set(tenant_id)
    current_user_id.set(user_id)
    current_agent_id.set(agent_id)
