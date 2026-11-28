"""Request-scoped execution context.

ContextVars carry the authenticated principal, tenant, agent, conversation, client capabilities and run-scoped
resource allowlists (knowledge bases, skills, artifacts, tool approval policies) through the execution stack, so
tools and services read them without threading parameters. This module also builds the principals that background
work runs as.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from threading import RLock
from typing import TYPE_CHECKING, Any, Literal, get_args

from framework.budget.context import BudgetContext, BudgetSubject
from framework.execution.runtime_scope_snapshot import RuntimeScopeSnapshot
from framework.identity.principal import (
    AuthenticatedPrincipal,
    DelegatedActor,
    PrincipalKind,
    PrincipalRef,
    parse_canonical_principal_id,
)
from framework.logging.enhanced_logger import get_logger
from framework.models.approval_models import ApprovalConfig
from framework.models.enums import NON_INTERACTIVE_ORIGIN_TYPES
from framework.models.memory_policy import MemoryPolicy

if TYPE_CHECKING:
    from framework.execution.runtime_context import RuntimeContext
    from framework.knowledge.scope_policy import KnowledgeBaseScopeProjection
    from framework.services.runtime_resource_catalog import RuntimeResourceCatalog

logger = get_logger()

ToolApprovalPolicy = Literal["always", "never"]
_TOOL_APPROVAL_POLICIES: frozenset[str] = frozenset(get_args(ToolApprovalPolicy))

# Context vars for request-scoped data (thread-safe and async-safe)
current_bearer_token: ContextVar[str | None] = ContextVar("current_bearer_token", default=None)
current_auth_principal: ContextVar[AuthenticatedPrincipal | None] = ContextVar("current_auth_principal", default=None)
current_tenant_id: ContextVar[str | None] = ContextVar("current_tenant_id", default=None)
current_agent_id: ContextVar[str | None] = ContextVar("current_agent_id", default=None)
current_agent_name: ContextVar[str | None] = ContextVar("current_agent_name", default=None)
current_conversation_id: ContextVar[str | None] = ContextVar("current_conversation_id", default=None)
current_conversation_metadata: ContextVar[dict[str, Any] | None] = ContextVar(
    "current_conversation_metadata", default=None
)
current_is_tenant_admin: ContextVar[bool] = ContextVar("current_is_tenant_admin", default=False)
current_request_cache: ContextVar[dict[str, Any] | None] = ContextVar("current_request_cache", default=None)
current_personalization: ContextVar[dict[str, Any] | None] = ContextVar("current_personalization", default=None)
current_memory_policy: ContextVar[MemoryPolicy | None] = ContextVar("current_memory_policy", default=None)
current_memory_enabled: ContextVar[bool | None] = ContextVar("current_memory_enabled", default=None)
current_tools: ContextVar[frozenset[str] | None] = ContextVar("current_tools", default=None)
current_runtime_resources: ContextVar[RuntimeResourceCatalog | None] = ContextVar(
    "current_runtime_resources", default=None
)
current_interactive_client: ContextVar[bool] = ContextVar("current_interactive_client", default=False)
_REQUEST_CACHE_UPDATE_LOCK = RLock()


def _validate_required_context_value(value: object, field_name: str) -> str:
    """Validate a required context string without repairing it."""
    if value is None:
        raise ValueError(f"{field_name} is required")
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string when provided")
    if not value:
        raise ValueError(f"{field_name} cannot be empty when provided")
    if value != value.strip():
        raise ValueError(f"{field_name} cannot include leading or trailing whitespace")
    return value


def _validate_optional_context_value(value: object, field_name: str) -> str | None:
    """Validate an optional context string; ``None`` means unset."""
    return None if value is None else _validate_required_context_value(value, field_name)


def _validate_context_bool(value: object, field_name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{field_name} must be a boolean")
    return value


def _validate_context_string_list(values: Any, field_name: str) -> list[str]:
    """Validate a context allowlist without dropping or repairing entries."""
    if not isinstance(values, list):
        raise ValueError(f"{field_name} must be a list of strings")
    for item in values:
        _validate_required_context_value(item, f"{field_name}[]")
    return list(values)


def _validate_context_string_set(values: Any, field_name: str) -> frozenset[str]:
    if not isinstance(values, (frozenset, set, list, tuple)):
        raise ValueError(f"{field_name} must be a collection of strings")
    return frozenset(_validate_required_context_value(item, f"{field_name}[]") for item in values)


def set_bearer_token(token: str | None) -> None:
    """Set the caller's access token, which tools forward to authenticated APIs."""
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


def set_auth_principal(principal: AuthenticatedPrincipal | None) -> None:
    """Set the current rich auth principal, when available."""
    current_auth_principal.set(principal)


def get_auth_principal() -> AuthenticatedPrincipal | None:
    """Return the rich auth principal for the current execution context."""
    return current_auth_principal.get()


def set_interactive_client(interactive_client: bool) -> None:
    """Set whether the current caller can answer in-turn interaction prompts."""
    current_interactive_client.set(_validate_context_bool(interactive_client, "interactive_client"))


def is_interactive_client() -> bool:
    """Return whether this turn has a live client capable of user interaction."""
    return current_interactive_client.get()


def approval_can_reach_approver(*, interactive: bool) -> bool:
    """Return whether an approval request raised by this run can reach a person who can decide it.

    An interactive caller shows the approval card in-turn. A background async job acting for a delegated human
    projects its pending approvals into that human's conversation as ``needs_approval`` markers. Every other
    non-interactive run (scheduled service jobs, machine callers, headless API turns) has nobody to answer it.
    """
    if interactive:
        return True
    principal = current_auth_principal.get()
    return principal is not None and principal.token_use == "internal_proxy" and principal.delegated_actor is not None


def resolve_interactive_client(
    *,
    principal_kind: PrincipalKind | Literal["internal_proxy"] | None = None,
    automated: bool = False,
    origin_type: str | None = None,
    requested_interactive: bool | None = None,
) -> bool:
    """Resolve whether this run can answer approval/question prompts in-turn.

    A run with neither a principal nor an explicit flag has no known client, so it
    resolves to non-interactive: prompting tools return immediately instead of
    waiting for a person who is not there.
    """
    if principal_kind in {"service", "internal_proxy"} or automated:
        return False
    if origin_type in NON_INTERACTIVE_ORIGIN_TYPES:
        return False
    if requested_interactive is not None:
        return requested_interactive
    return principal_kind is not None


def set_tenant_context(tenant_id: str) -> None:
    """Set the tenant name for the current execution context."""
    current_tenant_id.set(_validate_required_context_value(tenant_id, "tenant_id"))


def get_tenant_context() -> tuple[str | None, str | None]:
    """Return ``(tenant_id, user_id)`` from the current execution context; either may be ``None``."""
    return (current_tenant_id.get(), get_user_id())


def get_tenant_id() -> str | None:
    """Get only the tenant ID from context."""
    return current_tenant_id.get()


def get_user_id() -> str | None:
    """Get the durable user ID from the one authenticated-principal context."""
    principal = current_auth_principal.get()
    return principal.user_id if principal is not None else None


def get_effective_user_subject() -> str | None:
    """Return the verified human subject used by external user-owned contracts."""
    principal = current_auth_principal.get()
    if principal is None or principal.principal_kind != "human" or principal.identity.provider == "slack":
        return None
    return principal.identity.subject


def set_is_tenant_admin(is_tenant_admin: bool) -> None:
    """Set whether the current principal has tenant-admin read privileges."""
    current_is_tenant_admin.set(_validate_context_bool(is_tenant_admin, "is_tenant_admin"))


def get_is_tenant_admin() -> bool:
    """Return whether the current principal has tenant-admin read privileges."""
    return current_is_tenant_admin.get()


def set_agent_id(agent_id: str | None) -> None:
    """Set the executing agent's id, which scopes agent-assigned resources such as knowledge bases."""
    current_agent_id.set(_validate_optional_context_value(agent_id, "agent_id"))


def get_agent_id() -> str | None:
    """Return the executing agent's id, or ``None`` outside an agent run."""
    return current_agent_id.get()


def set_agent_name(agent_name: str | None) -> None:
    """Set the executing agent's name (for example ``MainAgent``).

    The LLM-usage recorder reads it to attribute cost rows to a specific agent or sub-agent. An agent's ``run``
    sets it when it enters its turn loop, and a sub-agent's return restores the parent's value.
    """
    current_agent_name.set(_validate_optional_context_value(agent_name, "agent_name"))


def get_agent_name() -> str | None:
    """Return the agent name currently bound to the execution context."""
    return current_agent_name.get()


def set_conversation_id(conversation_id: str | None) -> None:
    """Set the active conversation id for prompt blocks that cache per conversation."""
    current_conversation_id.set(_validate_optional_context_value(conversation_id, "conversation_id"))


def get_conversation_id() -> str | None:
    """Return the active conversation id for the current execution context."""
    return current_conversation_id.get()


def set_conversation_metadata(metadata: dict[str, Any] | None) -> None:
    """Set a request-local snapshot of the active conversation metadata."""
    current_conversation_metadata.set(dict(metadata) if metadata is not None else None)


def get_conversation_metadata() -> dict[str, Any]:
    """Return a copy of active conversation metadata for prompt rendering."""
    return dict(current_conversation_metadata.get() or {})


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
_REQUEST_CACHE_KNOWLEDGE_BASE_SCOPE_KEY = "knowledge_base_scope_authority"
_REQUEST_CACHE_SKILLS_KEY = "scoped_skills"
_REQUEST_CACHE_ARTIFACTS_KEY = "scoped_artifacts"
_REQUEST_CACHE_TOOL_APPROVAL_POLICIES_KEY = "tool_approval_policies"
_REQUEST_CACHE_GOAL_MODE_ACTIVE_KEY = "goal_mode_active"


def _set_request_cache_value(key: str, value: Any) -> None:
    with _REQUEST_CACHE_UPDATE_LOCK:
        cache = dict(current_request_cache.get() or {})
        cache[key] = value
        current_request_cache.set(cache)


def _clear_request_cache_value(key: str) -> None:
    with _REQUEST_CACHE_UPDATE_LOCK:
        cache = current_request_cache.get()
        if cache is not None:
            next_cache = dict(cache)
            next_cache.pop(key, None)
            current_request_cache.set(next_cache)


def _set_request_cache_id_list(key: str, ids: list[str] | None, field_name: str) -> None:
    if ids is None:
        _clear_request_cache_value(key)
    else:
        _set_request_cache_value(key, _validate_context_string_list(ids, field_name))


def _get_request_cache_id_list(key: str) -> list[str] | None:
    cache = current_request_cache.get()
    if cache is None or key not in cache:
        return None
    return list(cache[key])


def set_knowledge_bases(knowledge_base_ids: list[str] | None) -> None:
    """Set the run-scoped knowledge base allowlist (resource ids); ``None`` removes it.

    The ``available_knowledge_bases`` prompt block and the retrieval tool both intersect these with the agent's
    assignments, so the allowlist can never grant a knowledge base the agent is not entitled to.
    """
    _set_request_cache_id_list(_REQUEST_CACHE_KNOWLEDGE_BASES_KEY, knowledge_base_ids, "knowledge_base_ids")


def get_knowledge_bases() -> list[str] | None:
    """Return the run-scoped knowledge base allowlist, or ``None`` when the run has none."""
    return _get_request_cache_id_list(_REQUEST_CACHE_KNOWLEDGE_BASES_KEY)


def set_knowledge_base_scope(projection: KnowledgeBaseScopeProjection | None) -> None:
    """Bind the verified KB ownership/binding authority for this execution; ``None`` removes it."""
    from framework.knowledge.scope_policy import KnowledgeBaseScopeProjection

    if projection is None:
        _clear_request_cache_value(_REQUEST_CACHE_KNOWLEDGE_BASE_SCOPE_KEY)
        return
    if not isinstance(projection, KnowledgeBaseScopeProjection):
        raise ValueError("knowledge_base_scope must be a KnowledgeBaseScopeProjection")
    _set_request_cache_value(_REQUEST_CACHE_KNOWLEDGE_BASE_SCOPE_KEY, projection)


def get_knowledge_base_scope() -> KnowledgeBaseScopeProjection | None:
    """Return the bound KB authority projection.

    ``None`` means the execution has no saved projection, and KB reads fall back to the principal's own
    runtime scope (``framework.knowledge.scope_policy``).
    """
    cache = current_request_cache.get()
    return None if cache is None else cache.get(_REQUEST_CACHE_KNOWLEDGE_BASE_SCOPE_KEY)


def set_skills(skill_ids: list[str] | None) -> None:
    """Set the run-scoped skill allowlist (resource ids); ``None`` removes it.

    The ``available_skills`` prompt block intersects these with the agent's assigned skills, so the allowlist
    never grants beyond entitlement.
    """
    _set_request_cache_id_list(_REQUEST_CACHE_SKILLS_KEY, skill_ids, "skill_ids")


def get_skills() -> list[str] | None:
    """Return the run-scoped skill allowlist, or ``None`` when the run has none."""
    return _get_request_cache_id_list(_REQUEST_CACHE_SKILLS_KEY)


def set_artifacts(artifact_ids: list[str] | None) -> None:
    """Set the run-scoped artifact allowlist (resource ids); ``None`` removes it.

    The ``available_artifacts`` prompt block intersects these with the agent's assigned artifacts, so the
    allowlist never grants beyond entitlement.
    """
    _set_request_cache_id_list(_REQUEST_CACHE_ARTIFACTS_KEY, artifact_ids, "artifact_ids")


def get_artifacts() -> list[str] | None:
    """Return the run-scoped artifact allowlist, or ``None`` when the run has none."""
    return _get_request_cache_id_list(_REQUEST_CACHE_ARTIFACTS_KEY)


def _tool_approval_policy_names(policy: dict[str, Any], key: ToolApprovalPolicy) -> list[str]:
    if key not in policy:
        return []
    tool_names = _validate_context_string_list(policy[key], f"tool_approval_policies.{key}")
    if not tool_names:
        raise ValueError(f"tool_approval_policies.{key} cannot be empty")
    return tool_names


def _validated_tool_approval_policy(policy: str | dict[str, Any]) -> str | dict[str, list[str]]:
    """Validate a run approval policy in the request contract shape.

    The shape is the request contract after endpoint validation has resolved tool ids/names to runtime tool names:
    - "always" / "never" for every enabled tool.
    - {"always": [...], "never": [...]} for per-tool overrides.
    """
    if isinstance(policy, str):
        if policy not in _TOOL_APPROVAL_POLICIES:
            raise ValueError("tool approval policy must be 'always' or 'never'")
        return policy

    if not isinstance(policy, dict):
        raise ValueError("tool approval policy must be a string, object, or None")

    unsupported_keys = sorted(repr(key) for key in policy if key not in _TOOL_APPROVAL_POLICIES)
    if unsupported_keys:
        raise ValueError(f"tool approval policy has unsupported keys: {', '.join(unsupported_keys)}")

    always_require_approval = _tool_approval_policy_names(policy, "always")
    never_require_approval = _tool_approval_policy_names(policy, "never")
    if not always_require_approval and not never_require_approval:
        raise ValueError("tool approval policy must include at least one tool name")
    conflict = set(always_require_approval) & set(never_require_approval)
    if conflict:
        raise ValueError(f"tool approval policy has conflicting tool names: {sorted(conflict)}")

    context_policy: dict[str, list[str]] = {}
    if always_require_approval:
        context_policy["always"] = always_require_approval
    if never_require_approval:
        context_policy["never"] = never_require_approval
    return context_policy


def set_tool_approval_policies(policy: str | dict[str, Any] | None) -> None:
    """Set run-scoped tool approval policy overrides; ``None`` removes them."""
    if policy is None:
        _clear_request_cache_value(_REQUEST_CACHE_TOOL_APPROVAL_POLICIES_KEY)
        return
    _set_request_cache_value(_REQUEST_CACHE_TOOL_APPROVAL_POLICIES_KEY, _validated_tool_approval_policy(policy))


_TOOL_RUNTIME_SCOPE_KEYS = (
    _REQUEST_CACHE_KNOWLEDGE_BASES_KEY,
    _REQUEST_CACHE_KNOWLEDGE_BASE_SCOPE_KEY,
    _REQUEST_CACHE_SKILLS_KEY,
    _REQUEST_CACHE_ARTIFACTS_KEY,
    _REQUEST_CACHE_TOOL_APPROVAL_POLICIES_KEY,
    _REQUEST_CACHE_GOAL_MODE_ACTIVE_KEY,
)


@contextmanager
def bind_tool_runtime_scopes(
    *,
    knowledge_bases: list[str] | None,
    knowledge_base_scope: KnowledgeBaseScopeProjection | None,
    skills: list[str] | None,
    artifacts: list[str] | None,
    tool_approval_policies: str | dict[str, Any] | None,
    goal_mode_active: bool,
) -> Iterator[None]:
    """Bind one tool call's resource allowlists, approval policies and goal mode, then restore the previous values.

    Values pass the same validation as their setters; ``None`` leaves a scope unset for the call. They are written
    into the request cache in place (one is created when the call has none), so request-scoped state that services
    memoize in that cache during the call stays shared with the request.
    """
    from framework.knowledge.scope_policy import KnowledgeBaseScopeProjection

    scoped: dict[str, Any] = {
        _REQUEST_CACHE_GOAL_MODE_ACTIVE_KEY: _validate_context_bool(goal_mode_active, "goal_mode_active")
    }
    for key, ids, field_name in (
        (_REQUEST_CACHE_KNOWLEDGE_BASES_KEY, knowledge_bases, "knowledge_base_ids"),
        (_REQUEST_CACHE_SKILLS_KEY, skills, "skill_ids"),
        (_REQUEST_CACHE_ARTIFACTS_KEY, artifacts, "artifact_ids"),
    ):
        if ids is not None:
            scoped[key] = _validate_context_string_list(ids, field_name)
    if knowledge_base_scope is not None:
        if not isinstance(knowledge_base_scope, KnowledgeBaseScopeProjection):
            raise ValueError("knowledge_base_scope must be a KnowledgeBaseScopeProjection")
        scoped[_REQUEST_CACHE_KNOWLEDGE_BASE_SCOPE_KEY] = knowledge_base_scope
    if tool_approval_policies is not None:
        scoped[_REQUEST_CACHE_TOOL_APPROVAL_POLICIES_KEY] = _validated_tool_approval_policy(tool_approval_policies)

    original_cache = current_request_cache.get()
    cache = original_cache if original_cache is not None else {}
    with _REQUEST_CACHE_UPDATE_LOCK:
        previous = {key: (key in cache, cache.get(key)) for key in _TOOL_RUNTIME_SCOPE_KEYS}
        for key in _TOOL_RUNTIME_SCOPE_KEYS:
            cache.pop(key, None)
        cache.update(scoped)
    token = current_request_cache.set(cache)
    try:
        yield
    finally:
        with _REQUEST_CACHE_UPDATE_LOCK:
            for key, (was_present, value) in previous.items():
                if was_present:
                    cache[key] = value
                else:
                    cache.pop(key, None)
        current_request_cache.reset(token)


def bind_tool_approval_policies_from_request_context(request_context: RuntimeContext | None) -> None:
    """Bind the run's approval policy overrides, including those a background job carried."""
    if request_context is None:
        return
    set_tool_approval_policies(request_context.tool_approval_policies)


def bind_client_capabilities_from_request_context(request_context: RuntimeContext | None) -> None:
    """Bind whether the run's caller can answer in-turn prompts."""
    if request_context is None:
        return
    principal = current_auth_principal.get()
    if principal is None:
        principal_kind = None
    elif principal.token_use == "internal_proxy":
        principal_kind = "internal_proxy"
    else:
        principal_kind = principal.principal_kind
    set_interactive_client(
        resolve_interactive_client(
            principal_kind=principal_kind,
            automated=request_context.automated,
            origin_type=request_context.origin_type,
            requested_interactive=request_context.interactive_client,
        )
    )


def is_goal_mode_active() -> bool:
    """Return the goal scope bound by the executing agent, never catalog state."""
    cache = current_request_cache.get()
    return cache is not None and cache.get(_REQUEST_CACHE_GOAL_MODE_ACTIVE_KEY) is True


def bind_goal_mode_active(goal_mode_active: bool) -> None:
    """Bind whether this run executes in goal mode."""
    _set_request_cache_value(_REQUEST_CACHE_GOAL_MODE_ACTIVE_KEY, goal_mode_active)


def bind_resource_scopes_from_request_context(request_context: RuntimeContext | None) -> None:
    """Bind the run's goal mode and resource allowlists, including those a background job carried."""
    if request_context is None:
        return
    bind_goal_mode_active(request_context.goal_mode_active)
    set_knowledge_bases(request_context.knowledge_bases)
    set_knowledge_base_scope(request_context.knowledge_base_scope)
    set_skills(request_context.skills)
    set_artifacts(request_context.artifacts)


def get_tool_approval_policy(tool_name: str) -> ToolApprovalPolicy | None:
    """Return the run-scoped approval policy for ``tool_name`` if one exists."""
    validated_tool_name = _validate_required_context_value(tool_name, "tool_name")

    cache = current_request_cache.get()
    if cache is None:
        return None
    policy = cache.get(_REQUEST_CACHE_TOOL_APPROVAL_POLICIES_KEY)
    if policy == "always" or policy == "never":
        return policy
    if not isinstance(policy, dict):
        return None
    never = policy.get("never")
    if isinstance(never, list) and validated_tool_name in never:
        return "never"
    always = policy.get("always")
    if isinstance(always, list) and validated_tool_name in always:
        return "always"
    return None


def apply_tool_approval_policy(
    tool_name: str,
    approval_config: ApprovalConfig | None,
    *,
    policy: ToolApprovalPolicy | None,
    declared_approval_config: ApprovalConfig | None,
) -> ApprovalConfig | None:
    """Apply a run approval policy to a tool's default/agent config.

    ``policy`` is the run's policy for ``tool_name`` (``get_tool_approval_policy`` for the
    current request, or the policy a continued background job persisted).
    ``declared_approval_config`` is the executable's own declared contract. When it sets
    ``policy_overridable=False``, a run policy of ``never`` leaves ``approval_config`` in force.
    """
    if policy is not None and policy not in _TOOL_APPROVAL_POLICIES:
        raise ValueError("Tool approval policy must be 'always', 'never', or None")
    if policy == "never":
        if declared_approval_config is not None and not declared_approval_config.policy_overridable:
            logger.warning(
                "Run approval policy 'never' ignored for a tool whose approval cannot be overridden",
                event="tool_approval_policy_never_refused",
                data={"tool_name": tool_name},
            )
            return approval_config
        return None
    if policy == "always":
        if approval_config is not None:
            return approval_config.model_copy(update={"enabled": True})
        return ApprovalConfig.model_validate({"enabled": True})
    return approval_config


def set_personalization(data: dict[str, Any] | None) -> None:
    """Set personalization data for the current request."""
    current_personalization.set(data)


def get_personalization() -> dict[str, Any] | None:
    """Get personalization data from the current request context."""
    return current_personalization.get()


def set_memory_policy(policy: MemoryPolicy, *, memory_enabled: bool) -> None:
    """Bind the run's resolved memory policy and whether memory is on for the run."""
    if not isinstance(policy, MemoryPolicy):
        raise TypeError("memory policy must be a MemoryPolicy")
    if type(memory_enabled) is not bool:
        raise TypeError("memory_enabled must be a bool")
    current_memory_policy.set(policy)
    current_memory_enabled.set(memory_enabled)


@contextmanager
def memory_policy_scope(policy: MemoryPolicy, *, memory_enabled: bool) -> Iterator[None]:
    """Bind the run's memory policy and switch for the block, then restore the enclosing binding."""
    if not isinstance(policy, MemoryPolicy):
        raise TypeError("memory policy must be a MemoryPolicy")
    if type(memory_enabled) is not bool:
        raise TypeError("memory_enabled must be a bool")
    policy_token = current_memory_policy.set(policy)
    enabled_token = current_memory_enabled.set(memory_enabled)
    try:
        yield
    finally:
        current_memory_enabled.reset(enabled_token)
        current_memory_policy.reset(policy_token)


def get_memory_policy() -> MemoryPolicy | None:
    """The run's resolved memory policy; None outside a run that resolved one."""
    return current_memory_policy.get()


def get_memory_enabled() -> bool | None:
    """Whether memory is on for the run; None outside a run that resolved it."""
    return current_memory_enabled.get()


def set_tools(tool_names: set[str] | frozenset[str] | list[str] | tuple[str, ...] | None) -> None:
    """Set the exact LLM-callable tool names available to this request."""
    current_tools.set(None if tool_names is None else _validate_context_string_set(tool_names, "tools"))


def get_tools() -> frozenset[str] | None:
    """Return the exact LLM-callable tool names available to this request, if resolved."""
    return current_tools.get()


def set_runtime_resources(resources: RuntimeResourceCatalog | None) -> None:
    """Bind this run's dependency-graph composition of skills, artifacts and unavailable producers."""
    current_runtime_resources.set(resources)


def get_runtime_resources() -> RuntimeResourceCatalog | None:
    """Return this run's bound resource composition, if resolved."""
    return current_runtime_resources.get()


def get_runtime_artifact_types() -> frozenset[str] | None:
    """Return the artifact type names available to this run, if resolved."""
    resources = current_runtime_resources.get()
    return None if resources is None else frozenset(artifact.name for artifact in resources.artifacts)


def _clear_request_scoped_state() -> None:
    """Reset data that must not leak between request roots."""
    current_agent_name.set(None)
    current_conversation_id.set(None)
    current_conversation_metadata.set(None)
    # Includes run-scoped KB, skill, artifact, and approval policy filters.
    current_request_cache.set(None)
    current_personalization.set(None)
    current_memory_policy.set(None)
    current_memory_enabled.set(None)
    current_tools.set(None)
    current_runtime_resources.set(None)


def clear_context() -> None:
    """Reset every context variable, including the DB-routing tenant and the tenant service tier."""
    from framework.database.connection import set_current_tenant
    from framework.llm.service_tier import clear_tenant_service_tier

    current_bearer_token.set(None)
    current_auth_principal.set(None)
    current_tenant_id.set(None)
    current_agent_id.set(None)
    current_is_tenant_admin.set(False)
    current_interactive_client.set(False)
    _clear_request_scoped_state()
    set_current_tenant(None)
    clear_tenant_service_tier()


def _background_budget_context(tenant_name: str, *, actor_identity: PrincipalRef) -> BudgetContext:
    """Tenant-only fallback for internal work with no originating budget snapshot.

    Work that cannot preserve its originating runtime budget is charged to the
    tenant. Per-user and per-team guardrails are switched off rather than left
    advertised without an identity to satisfy them.

    This mirrors what a scope provider returns for a null scope path, and it is
    computed rather than resolved so that building a principal stays
    synchronous - it is a public seam that org extensions call.
    """
    from framework.budget.providers import tenant_budget_context

    context = tenant_budget_context(tenant_name)
    actor_subject = BudgetSubject(
        provider=actor_identity.provider,
        subjectType="user" if actor_identity.kind == "human" else actor_identity.kind,
        subjectId=actor_identity.user_id,
    )
    return context.model_copy(update={"actor_subject": actor_subject, "enabled_guardrail_kinds": ()})


def build_internal_proxy_principal(
    *,
    tenant_id: str,
    user_id: str,
    runtime_budget_context: BudgetContext | None = None,
    runtime_scope_snapshot: RuntimeScopeSnapshot | None = None,
) -> AuthenticatedPrincipal:
    """Build the principal used by background workers acting through internal proxy auth."""
    validated_tenant_id = _validate_required_context_value(tenant_id, "tenant_id")
    validated_user_id = _validate_required_context_value(user_id, "user_id")
    actor_identity = parse_canonical_principal_id(validated_user_id)
    if actor_identity.kind != "human":
        raise ValueError("internal proxy delegated actor must be human")
    credential_identity = PrincipalRef(
        provider="agentflow",
        issuer="agentflow://internal-proxy",
        subject="background-worker",
        kind="service",
    )
    return AuthenticatedPrincipal(
        identity=actor_identity,
        credential_identity=credential_identity,
        delegated_actor=DelegatedActor(identity=actor_identity),
        tenant_name=validated_tenant_id,
        token_scopes=("agentflow:background_async",),
        token_use="internal_proxy",
        runtime_budget_context=(
            runtime_budget_context
            if runtime_budget_context is not None
            else _background_budget_context(validated_tenant_id, actor_identity=actor_identity)
        ),
        **(runtime_scope_snapshot.principal_updates() if runtime_scope_snapshot is not None else {}),
    )


def build_service_principal(
    *,
    tenant_id: str,
    runtime_budget_context: BudgetContext | None = None,
    runtime_scope_snapshot: RuntimeScopeSnapshot | None = None,
) -> AuthenticatedPrincipal:
    """Build a tenant-scoped service principal for background jobs with no delegated human.

    Tenant-wide scheduled jobs act for the whole tenant with an explicit service
    identity, distinct from ``build_internal_proxy_principal``, which delegates a human.
    """
    validated_tenant_id = _validate_required_context_value(tenant_id, "tenant_id")
    service_identity = PrincipalRef(
        provider="agentflow",
        issuer="agentflow://scheduled-jobs",
        subject="background-worker",
        kind="service",
    )
    return AuthenticatedPrincipal(
        identity=service_identity,
        tenant_name=validated_tenant_id,
        token_scopes=("agentflow:background_async",),
        token_use="internal_proxy",
        runtime_budget_context=(
            runtime_budget_context
            if runtime_budget_context is not None
            else _background_budget_context(validated_tenant_id, actor_identity=service_identity)
        ),
        **(runtime_scope_snapshot.principal_updates() if runtime_scope_snapshot is not None else {}),
    )


# Owns every evaluation candidate and judge conversation. It never executes or funds a turn: the run owner still
# funds dispatch and the eval-environment persona still acts for tools; humans read these conversations only
# through the viewer share each evaluation dispatch grants.
EVALUATION_SERVICE_IDENTITY = PrincipalRef(
    provider="agentflow",
    issuer="agentflow://evaluations",
    subject="evaluation-runner",
    kind="service",
)


@contextmanager
def service_principal_context(
    tenant_id: str,
    *,
    runtime_budget_context: BudgetContext | None = None,
    runtime_scope_snapshot: RuntimeScopeSnapshot | None = None,
) -> Iterator[None]:
    """Scope a block to a tenant service principal, restoring prior context on exit.

    Sets only the tool-context tenant + auth principal that auth-aware tools read.
    It deliberately does NOT touch the DB-routing tenant (``connection`` layer),
    which the caller owns via ``connection.tenant_context`` — so it is safe to use
    inside that block without dropping the session's tenant. Unlike ``clear_context``
    it resets to the prior values rather than clearing everything.
    """
    validated_tenant_id = _validate_required_context_value(tenant_id, "tenant_id")
    tenant_token = current_tenant_id.set(validated_tenant_id)
    principal_token = current_auth_principal.set(
        build_service_principal(
            tenant_id=validated_tenant_id,
            runtime_budget_context=runtime_budget_context,
            runtime_scope_snapshot=runtime_scope_snapshot,
        )
    )
    try:
        yield
    finally:
        current_auth_principal.reset(principal_token)
        current_tenant_id.reset(tenant_token)


def set_full_context(
    *,
    bearer_token: str | None,
    auth_principal: AuthenticatedPrincipal,
    agent_id: str | None = None,
    is_tenant_admin: bool = False,
) -> None:
    """Bind a request root's identity and reset every request-scoped value.

    The tenant and user come from ``auth_principal``. ``is_tenant_admin`` says whether the principal may read
    tenant-wide private knowledge bases.
    """
    validated_tenant_id = _validate_required_context_value(auth_principal.tenant_name, "auth_principal.tenant_name")
    _validate_required_context_value(auth_principal.user_id, "auth_principal.user_id")
    validated_agent_id = _validate_optional_context_value(agent_id, "agent_id")
    validated_is_tenant_admin = _validate_context_bool(is_tenant_admin, "is_tenant_admin")

    set_bearer_token(bearer_token)
    set_auth_principal(auth_principal)
    current_tenant_id.set(validated_tenant_id)
    current_agent_id.set(validated_agent_id)
    current_is_tenant_admin.set(validated_is_tenant_admin)
    current_interactive_client.set(False)
    _clear_request_scoped_state()
