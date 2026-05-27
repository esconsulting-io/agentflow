"""
Tool Execution Context Management

Provides context variables for passing bearer tokens and tenant information
through the execution stack to tools that need user authentication.

Uses Python's contextvars for thread-safe, async-safe context propagation.
"""

from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class AuthPrincipal:
    """Request principal metadata available to tools."""

    principal_type: str
    subject: str
    user_id: str | None = None
    client_id: str | None = None
    tenant_id: str | None = None
    account_id: str | None = None
    authorized_account_id: str | None = None
    parent_account_id: str | None = None
    root_account_id: str | None = None
    account_type: str | None = None
    role: str | None = None
    scopes: tuple[str, ...] = ()
    token_use: str | None = None
    deployment_env: str | None = None
    raw_token: str | None = field(default=None, repr=False)
    claims: dict[str, Any] = field(default_factory=dict, repr=False)


# Context vars for request-scoped data (thread-safe and async-safe)
current_bearer_token: ContextVar[str | None] = ContextVar("current_bearer_token", default=None)
current_auth_principal: ContextVar[AuthPrincipal | None] = ContextVar("current_auth_principal", default=None)
current_tenant_id: ContextVar[str | None] = ContextVar("current_tenant_id", default=None)
current_user_id: ContextVar[str | None] = ContextVar("current_user_id", default=None)
current_agent_id: ContextVar[str | None] = ContextVar("current_agent_id", default=None)
current_agent_name: ContextVar[str | None] = ContextVar("current_agent_name", default=None)
current_is_tenant_admin: ContextVar[bool] = ContextVar("current_is_tenant_admin", default=False)
current_request_cache: ContextVar[dict[str, Any] | None] = ContextVar("current_request_cache", default=None)
current_personalization: ContextVar[dict[str, Any] | None] = ContextVar("current_personalization", default=None)
current_memory_policy: ContextVar[dict[str, Any] | None] = ContextVar("current_memory_policy", default=None)


def _validate_optional_context_value(value: str | None, field_name: str) -> str | None:
    """Validate optional context string values without repairing them."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string when provided")
    if not value:
        raise ValueError(f"{field_name} cannot be empty when provided")
    if value != value.strip():
        raise ValueError(f"{field_name} cannot include leading or trailing whitespace")
    return value


def _validate_required_context_value(value: str | None, field_name: str) -> str:
    """Validate required context values and reject missing/blank entries."""
    if value is None:
        raise ValueError(f"{field_name} is required")
    validated = _validate_optional_context_value(value, field_name)
    if validated is None:
        raise ValueError(f"{field_name} is required")
    return validated


def _validate_context_string_list(values: list[str], field_name: str) -> list[str]:
    """Validate a context allowlist without dropping or repairing entries."""
    if not isinstance(values, list):
        raise ValueError(f"{field_name} must be a list of strings")
    for item in values:
        _validate_required_context_value(item, f"{field_name}[]")
    return list(values)


def set_bearer_token(token: str | None) -> None:
    """
    Set bearer token for current execution context.

    Args:
        token: Auth0 access token to use for tool authentication
    """
    current_bearer_token.set(_validate_optional_context_value(token, "bearer_token"))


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


def set_auth_principal(principal: AuthPrincipal | None) -> None:
    """Set the current rich auth principal, when available."""
    current_auth_principal.set(principal)


def get_auth_principal() -> AuthPrincipal | None:
    """Return the rich auth principal for the current execution context."""
    return current_auth_principal.get()


def set_tenant_context(tenant_id: str, user_id: str | None) -> None:
    """
    Set tenant and user IDs for current execution context.

    Args:
        tenant_id: Tenant UUID
        user_id: User UUID or None
    """
    current_tenant_id.set(_validate_required_context_value(tenant_id, "tenant_id"))
    current_user_id.set(_validate_optional_context_value(user_id, "user_id"))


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


def set_is_tenant_admin(is_tenant_admin: bool) -> None:
    """Set whether the current principal has tenant-admin read privileges."""
    current_is_tenant_admin.set(bool(is_tenant_admin))


def get_is_tenant_admin() -> bool:
    """Return whether the current principal has tenant-admin read privileges."""
    return current_is_tenant_admin.get()


def set_agent_id(agent_id: str | None) -> None:
    """
    Set agent ID for current execution context.

    Args:
        agent_id: Agent UUID for KB access filtering
    """
    current_agent_id.set(_validate_optional_context_value(agent_id, "agent_id"))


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
            available_kbs = await get_knowledge_bases(agent_id)
    """
    return current_agent_id.get()


def set_agent_name(agent_name: str | None) -> None:
    """Set the human-readable agent name for the current execution context.

    Mirrors ``set_agent_id`` but stores the agent's display name (e.g.
    ``MainAgent``, ``RecordsTable``, ``SnowflakeAgent``) so the LLM-usage
    recorder can attribute cost rows to a specific sub-agent. The contextvar
    is set every time an Agent's ``run`` enters its turn loop and restored
    on sub-agent return.
    """
    current_agent_name.set(_validate_optional_context_value(agent_name, "agent_name"))


def get_agent_name() -> str | None:
    """Return the agent name currently bound to the execution context."""
    return current_agent_name.get()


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


_REQUEST_CACHE_KNOWLEDGE_BASES_KEY = "scoped_knowledge_bases"
_REQUEST_CACHE_SKILLS_KEY = "scoped_skills"
_REQUEST_CACHE_ARTIFACTS_KEY = "scoped_artifacts"
_REQUEST_CACHE_APPROVAL_BYPASS_TOOLS_KEY = "approval_bypass_tools"


def set_knowledge_bases(knowledge_base_ids: list[str]) -> None:
    """Set run-scoped knowledge_base allowlist (resource ids).

    The ``available_knowledge_bases`` prompt block + the retrieval tool both
    intersect these with the agent's assignments. Allowlist semantics — the
    override can never grant a KB the agent isn't entitled to.
    """
    cache = ensure_request_cache()
    cache[_REQUEST_CACHE_KNOWLEDGE_BASES_KEY] = _validate_context_string_list(
        knowledge_base_ids,
        "knowledge_base_ids",
    )


def get_knowledge_bases() -> list[str] | None:
    cache = current_request_cache.get()
    if cache is None:
        return None
    ids = cache.get(_REQUEST_CACHE_KNOWLEDGE_BASES_KEY)
    return list(ids) if isinstance(ids, list) else None


def set_skills(skill_ids: list[str]) -> None:
    """Set run-scoped skill allowlist (resource ids).

    The ``available_skills`` prompt block intersects these with the agent's
    assigned skills. Allowlist semantics — never grants beyond entitlement.
    """
    cache = ensure_request_cache()
    cache[_REQUEST_CACHE_SKILLS_KEY] = _validate_context_string_list(skill_ids, "skill_ids")


def get_skills() -> list[str] | None:
    cache = current_request_cache.get()
    if cache is None:
        return None
    ids = cache.get(_REQUEST_CACHE_SKILLS_KEY)
    return list(ids) if isinstance(ids, list) else None


def set_artifacts(artifact_ids: list[str]) -> None:
    """Set run-scoped artifact allowlist (resource ids).

    The ``available_artifacts`` prompt block intersects these with the agent's
    assigned artifacts. Allowlist semantics — never grants beyond entitlement.
    """
    cache = ensure_request_cache()
    cache[_REQUEST_CACHE_ARTIFACTS_KEY] = _validate_context_string_list(artifact_ids, "artifact_ids")


def get_artifacts() -> list[str] | None:
    cache = current_request_cache.get()
    if cache is None:
        return None
    ids = cache.get(_REQUEST_CACHE_ARTIFACTS_KEY)
    return list(ids) if isinstance(ids, list) else None


def set_tool_approval_bypass_allowlist(tool_names: list[str] | None) -> None:
    """Allow this run to bypass approval for explicitly selected tool names."""
    cache = ensure_request_cache()
    if tool_names is None:
        cache.pop(_REQUEST_CACHE_APPROVAL_BYPASS_TOOLS_KEY, None)
        return
    if not isinstance(tool_names, list):
        raise ValueError("tool_names must be a list of strings")
    if not tool_names:
        cache.pop(_REQUEST_CACHE_APPROVAL_BYPASS_TOOLS_KEY, None)
        return

    cache[_REQUEST_CACHE_APPROVAL_BYPASS_TOOLS_KEY] = _validate_context_string_list(tool_names, "tool_names")


def should_bypass_tool_approval(tool_name: str) -> bool:
    """Return whether the current run may bypass approval for ``tool_name``."""
    validated_tool_name = _validate_required_context_value(tool_name, "tool_name")

    cache = current_request_cache.get()
    if cache is None:
        return False
    tool_names = cache.get(_REQUEST_CACHE_APPROVAL_BYPASS_TOOLS_KEY)
    if not isinstance(tool_names, list):
        return False
    return validated_tool_name in tool_names


def set_personalization(data: dict[str, Any] | None) -> None:
    """Set personalization data for the current request."""
    current_personalization.set(data)


def get_personalization() -> dict[str, Any] | None:
    """Get personalization data from the current request context."""
    return current_personalization.get()


def set_memory_policy(data: dict[str, Any] | None) -> None:
    """Set memory retrieval/injection policy for the current request."""
    current_memory_policy.set(data)


def get_memory_policy() -> dict[str, Any] | None:
    """Get memory retrieval/injection policy for the current request."""
    return current_memory_policy.get()


def _clear_request_scoped_state() -> None:
    """Reset data that must not leak between request roots."""
    current_agent_name.set(None)
    # Includes run-scoped KB, skill, artifact, and approval-bypass filters.
    current_request_cache.set(None)
    current_personalization.set(None)
    current_memory_policy.set(None)


def clear_context() -> None:
    """Clear all context variables (useful for testing)."""
    from framework.database.connection import set_current_tenant

    current_bearer_token.set(None)
    current_auth_principal.set(None)
    current_tenant_id.set(None)
    current_user_id.set(None)
    current_agent_id.set(None)
    current_is_tenant_admin.set(False)
    _clear_request_scoped_state()
    set_current_tenant(None)


def _validate_auth_principal_context(auth_principal: AuthPrincipal, tenant_id: str, user_id: str) -> AuthPrincipal:
    if auth_principal.tenant_id != tenant_id:
        raise ValueError("auth_principal.tenant_id must match tenant_id")
    if auth_principal.user_id != user_id:
        raise ValueError("auth_principal.user_id must match user_id")
    return auth_principal


def set_full_context(
    bearer_token: str | None,
    tenant_id: str | None,
    user_id: str | None,
    agent_id: str | None = None,
    is_tenant_admin: bool = False,
    auth_principal: AuthPrincipal | None = None,
) -> None:
    """
    Set all context variables at once (convenience method).

    Args:
        bearer_token: Auth0 access token
        tenant_id: Tenant UUID
        user_id: User UUID
        agent_id: Agent UUID (optional, for KB access filtering)
        is_tenant_admin: Whether the principal may read tenant-wide private KBs
        auth_principal: Optional richer principal metadata for auth-aware tools
    """
    validated_tenant_id = _validate_required_context_value(tenant_id, "tenant_id")
    validated_user_id = _validate_required_context_value(user_id, "user_id")
    validated_agent_id = _validate_optional_context_value(agent_id, "agent_id")
    if auth_principal is None:
        effective_principal = AuthPrincipal(
            principal_type="user",
            subject=validated_user_id,
            user_id=validated_user_id,
            tenant_id=validated_tenant_id,
            raw_token=bearer_token,
        )
    else:
        effective_principal = _validate_auth_principal_context(
            auth_principal,
            tenant_id=validated_tenant_id,
            user_id=validated_user_id,
        )

    set_bearer_token(bearer_token)
    set_auth_principal(effective_principal)
    current_tenant_id.set(validated_tenant_id)
    current_user_id.set(validated_user_id)
    current_agent_id.set(validated_agent_id)
    current_is_tenant_admin.set(bool(is_tenant_admin))
    _clear_request_scoped_state()
