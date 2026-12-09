"""Typed, framework-injected context for code-defined tools."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
import copy
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Iterator, Literal, Mapping

from framework.artifacts.child_drafts import ArtifactAuthoringScope, artifact_authoring_scope
from framework.budget import BudgetContext, budget_context_scope
from framework.context.tool_context import (
    bind_tool_runtime_scopes,
    current_agent_id,
    current_conversation_id,
    current_interactive_client,
    get_agent_id,
    get_auth_principal,
    get_knowledge_base_scope,
    get_tenant_id,
    get_user_id,
    resolve_interactive_client,
)
from framework.evals.context import eval_environment_scope
from framework.exceptions import ToolError
from framework.execution.mcp_runtime_cache import McpRuntimeCache
from framework.execution.runtime_context import RETIRED_RUNTIME_CONTEXT_FIELDS, RuntimeContext
from framework.goals.outbound_actions import GoalAutonomy
from framework.knowledge.scope_policy import KnowledgeBaseScopeProjection
from framework.models.approval_models import ToolApprovalEvidence
from framework.models.memory_policy import MemoryPolicy
from framework.utils.validation import is_exact_str

if TYPE_CHECKING:
    from framework.connections.runtime import ToolConnections
    from framework.integrations.oauth_continuation import _OAuthContinuationAuthority
    from framework.tools.execution_safety import ToolOperation


@dataclass(frozen=True, slots=True)
class ToolExecutionContext:
    """Stable call coordinates for one tool invocation."""

    call_id: str
    # Native asynchronous transports return a receipt unless a caller requests the reply.
    blocking: bool = field(default=False, kw_only=True)
    # Set by Tool.run for the logical call, stable over approval and worker attempts.
    idempotency_key: str | None = None
    parent_call_id: str | None = None
    root_call_id: str | None = None
    # Local token budget for the receiving model; absent outside an agent run.
    result_model: str | None = None
    result_budget_tokens: int | None = None
    # The background job id when the calling agent is a background (non-blocking)
    # delegated child; ``None`` in root and blocking runs.
    background_task_id: str | None = None
    # Set by ``Tool.run`` only after the user approved this call on its approval card.
    user_approved: bool = False
    # Executor-owned consumed/current round and bounded policy counters. This
    # is not request input and contains no transcript or provider history.
    turn_budget_checkpoint: Mapping[str, int | bool] | None = None
    approved_evidence: ToolApprovalEvidence | None = field(default=None, repr=False)
    # The running tool's declared operation, set by ``Tool.run``; host write helpers require write or egress.
    operation: ToolOperation = "read"
    # The user gave or reviewed this call's arguments directly (a direct tool run, an artifact action), so no
    # model chose them and execution safety does not ask again.
    arguments_from_user: bool = False


@dataclass(frozen=True, slots=True)
class ToolConversationContext:
    """Conversation coordinates and the visible history at dispatch time."""

    conversation_id: str | None = None
    message_id: str | None = None
    history: tuple[Mapping[str, Any], ...] = ()


@dataclass(frozen=True, slots=True)
class ToolPrincipalContext:
    """Authenticated tenant, user, and executing-agent identity.

    ``user_id`` is the canonical principal id of whoever the call runs for. ``account_user_id`` is that id when it
    names a person's own account: the human principal every sign-in method resolves to (web, auth-service
    delegation, and a Slack or Teams member linked to their account). A service principal or an unlinked Slack or
    Teams member leaves it ``None``. ``user_email`` and ``user_display_name`` come from the authenticated human
    principal's credential (for a Slack or Teams turn, the workspace profile); a principal without them, such as
    a background worker, leaves them ``None``.
    """

    agent_id: str | None = None
    tenant_id: str | None = None
    user_id: str | None = None
    account_user_id: str | None = None
    user_email: str | None = None
    user_display_name: str | None = None


@dataclass(frozen=True, slots=True)
class ToolResourceScopes:
    """Already-resolved resource allowlists for the current run."""

    knowledge_bases: tuple[str, ...] | None = None
    knowledge_base_scope: KnowledgeBaseScopeProjection | None = None
    skills: tuple[str, ...] | None = None
    artifacts: tuple[str, ...] | None = None


@dataclass(frozen=True, slots=True)
class ToolClientContext:
    """Request capabilities that may affect safe tool behavior."""

    interactive: bool = True
    automated: bool = False
    origin_type: str | None = None
    agent_message_chain_id: str | None = None
    goal_mode_active: bool = False
    goal_unattended: bool = False
    goal_autonomy: GoalAutonomy | None = None
    artifact_viewer_id: str | None = None
    tool_approval_policies: str | Mapping[str, tuple[str, ...]] | None = None
    owner_pre_authorized_tools: tuple[str, ...] = ()
    eval_environment: str | None = None
    eval_tool_mocks: list[dict[str, Any]] = field(default_factory=list)
    tool_effects_mode: Literal["live", "isolated"] = "live"
    timezone: str | None = None
    """The requesting user's IANA timezone (``RuntimeContext.user_timezone``); None for runs that sent none."""


@dataclass(frozen=True, slots=True)
class ToolRuntimeContext:
    """The only hidden dependency-injection contract exposed to tool functions."""

    execution: ToolExecutionContext
    # The run's resolved memory policy (``effective_memory_policy``). None only for a call outside an agent's
    # policy: an artifact tool action, or a queued call whose stored snapshot predates the policy.
    memory_policy: MemoryPolicy | None
    # Whether saved memory is available to the run; past-chat access has its own permission.
    memory_enabled: bool
    chat_search_enabled: bool = field(default=False, kw_only=True)
    conversation: ToolConversationContext = field(default_factory=ToolConversationContext)
    identity: ToolPrincipalContext = field(default_factory=ToolPrincipalContext)
    resources: ToolResourceScopes = field(default_factory=ToolResourceScopes)
    client: ToolClientContext = field(default_factory=ToolClientContext)
    budget_context: BudgetContext | None = None
    cancellation_token: asyncio.Event | None = field(default=None, repr=False)
    # Conversation rows this call published or consumed outside its executor's seq block.
    # The executor orders subsequent writes after them; this never enters a tool result.
    observed_seqs: list[int] = field(default_factory=list, repr=False, compare=False)
    oauth_continuation_authority: _OAuthContinuationAuthority | None = field(default=None, repr=False, compare=False)
    mcp_runtime_cache: McpRuntimeCache = field(default_factory=McpRuntimeCache, repr=False, compare=False)
    # The connected accounts a tool declared with ``requires=``, bound by ``Tool`` for one execution from this
    # context's principal. ``None`` for a tool without connection requirements; never serialized.
    connections: ToolConnections | None = field(default=None, repr=False, compare=False)

    def require_connections(self) -> ToolConnections:
        """The bound connected accounts; raises when the tool declared no ``requires=``."""
        if self.connections is None:
            raise RuntimeError("runtime.connections is unbound: the tool declares no requires= connections")
        return self.connections


@dataclass(frozen=True, slots=True)
class ToolRuntimeSnapshot:
    """Serializable, non-secret runtime state for queued tool execution."""

    memory_enabled: bool
    chat_search_enabled: bool = field(default=False, kw_only=True)
    # None for a snapshot whose run carried no resolved policy; a queued call's stored payload may omit it.
    memory_policy: MemoryPolicy | None
    resources: ToolResourceScopes = field(default_factory=ToolResourceScopes)
    client: ToolClientContext = field(default_factory=ToolClientContext)
    budget_context: BudgetContext | None = None

    @classmethod
    def from_request_context(cls, request: RuntimeContext | None) -> ToolRuntimeSnapshot:
        resources, client, budget_context, memory_policy, memory_enabled = _project_request_context(request)
        return cls(
            memory_enabled=memory_enabled,
            chat_search_enabled=request.chat_search_enabled if request is not None else False,
            resources=resources,
            client=client,
            budget_context=budget_context,
            memory_policy=memory_policy,
        )

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any] | None) -> ToolRuntimeSnapshot:
        if payload is None:
            raise ValueError("tool_runtime is required")
        if not isinstance(payload, Mapping):
            raise ValueError("tool_runtime must be an object when provided")
        non_string_keys = [key for key in payload if not isinstance(key, str)]
        if non_string_keys:
            raise ValueError("tool_runtime field names must be strings")
        unknown = sorted(set(payload) - _TOOL_RUNTIME_SNAPSHOT_FIELDS - RETIRED_RUNTIME_CONTEXT_FIELDS)
        if unknown:
            raise ValueError(f"Unexpected tool_runtime fields: {', '.join(unknown)}")
        return cls.from_request_context(RuntimeContext.from_payload(payload))

    def to_payload(self) -> dict[str, Any]:
        return self.to_request_context().to_payload()

    def to_request_context(self) -> RuntimeContext:
        policies = self.client.tool_approval_policies
        return RuntimeContext(
            knowledge_bases=(
                list(self.resources.knowledge_bases) if self.resources.knowledge_bases is not None else None
            ),
            knowledge_base_scope=self.resources.knowledge_base_scope,
            skills=list(self.resources.skills) if self.resources.skills is not None else None,
            artifacts=list(self.resources.artifacts) if self.resources.artifacts is not None else None,
            interactive_client=self.client.interactive,
            automated=self.client.automated,
            origin_type=self.client.origin_type,
            agent_message_chain_id=self.client.agent_message_chain_id,
            eval_environment=self.client.eval_environment,
            eval_tool_mocks=copy.deepcopy(self.client.eval_tool_mocks),
            tool_effects_mode=self.client.tool_effects_mode,
            goal_mode_active=self.client.goal_mode_active,
            goal_unattended=self.client.goal_unattended,
            goal_autonomy=self.client.goal_autonomy,
            artifact_viewer_id=self.client.artifact_viewer_id,
            tool_approval_policies=(
                {key: list(values) for key, values in policies.items()} if isinstance(policies, Mapping) else policies
            ),
            user_timezone=self.client.timezone,
            owner_pre_authorized_tools=(
                list(self.client.owner_pre_authorized_tools) if self.client.owner_pre_authorized_tools else None
            ),
            budget_context=self.budget_context,
            memory_policy=self.memory_policy,
            memory_enabled=self.memory_enabled,
            chat_search_enabled=self.chat_search_enabled,
        )


_TOOL_RUNTIME_SNAPSHOT_FIELDS = frozenset(
    {
        "knowledge_bases",
        "knowledge_base_scope",
        "skills",
        "artifacts",
        "interactive_client",
        "automated",
        "origin_type",
        "agent_message_chain_id",
        "eval_environment",
        "eval_tool_mocks",
        "tool_effects_mode",
        "goal_mode_active",
        "goal_unattended",
        "goal_autonomy",
        "artifact_viewer_id",
        "tool_approval_policies",
        "user_timezone",
        "owner_pre_authorized_tools",
        "budget_context",
        "memory_policy",
        "memory_enabled",
        "chat_search_enabled",
    }
)


def _optional_exact_id(value: str | None, field_name: str) -> str | None:
    if value is None:
        return None
    if not is_exact_str(value):
        raise ValueError(f"tool runtime {field_name} must be a non-empty exact string when provided")
    return value


def _exact_id(value: str, field_name: str) -> str:
    validated = _optional_exact_id(value, field_name)
    if validated is None:
        raise ValueError(f"tool runtime {field_name} is required")
    return validated


def require_runtime_user_id(runtime: ToolRuntimeContext, tool_name: str) -> str:
    """Return the authenticated user a tool acts for, from its runtime; there is no ambient fallback."""
    user_id = runtime.identity.user_id
    if not user_id:
        raise ToolError(
            f"{tool_name} requires an authenticated user.",
            tool_name=tool_name,
            error_type="MISSING_CONTEXT",
            is_retryable=False,
        )
    return user_id


def _project_request_context(
    request_context: RuntimeContext | None,
) -> tuple[ToolResourceScopes, ToolClientContext, BudgetContext | None, MemoryPolicy | None, bool]:
    # A call with no request context belongs to no run, so it carries no memory consent.
    request = request_context.copy() if request_context is not None else RuntimeContext(memory_enabled=False)
    approval_policies: str | Mapping[str, tuple[str, ...]] | None
    if isinstance(request.tool_approval_policies, dict):
        approval_policies = MappingProxyType(
            {key: tuple(values) for key, values in request.tool_approval_policies.items()}
        )
    else:
        approval_policies = request.tool_approval_policies
    principal = get_auth_principal()
    principal_kind = None
    if principal is not None:
        principal_kind = "internal_proxy" if principal.is_internal_proxy else principal.principal_kind
    return (
        ToolResourceScopes(
            knowledge_bases=tuple(request.knowledge_bases) if request.knowledge_bases is not None else None,
            knowledge_base_scope=(
                request.knowledge_base_scope if request_context is not None else get_knowledge_base_scope()
            ),
            skills=tuple(request.skills) if request.skills is not None else None,
            artifacts=tuple(request.artifacts) if request.artifacts is not None else None,
        ),
        ToolClientContext(
            interactive=resolve_interactive_client(
                principal_kind=principal_kind,
                automated=request.automated,
                origin_type=request.origin_type,
                requested_interactive=request.interactive_client,
            ),
            automated=request.automated,
            origin_type=request.origin_type,
            agent_message_chain_id=request.agent_message_chain_id,
            eval_environment=request.eval_environment,
            eval_tool_mocks=copy.deepcopy(request.eval_tool_mocks),
            tool_effects_mode=request.tool_effects_mode,
            goal_mode_active=request.goal_mode_active,
            goal_unattended=request.goal_unattended,
            goal_autonomy=request.goal_autonomy,
            artifact_viewer_id=request.artifact_viewer_id,
            tool_approval_policies=approval_policies,
            owner_pre_authorized_tools=tuple(request.owner_pre_authorized_tools or ()),
            timezone=request.user_timezone,
        ),
        request.budget_context,
        request.memory_policy,
        request.memory_enabled,
    )


def build_tool_runtime_context(
    *,
    call_id: str,
    parent_call_id: str | None = None,
    root_call_id: str | None = None,
    conversation_id: str | None = None,
    message_id: str | None = None,
    conversation_history: list[dict[str, Any]] | None = None,
    agent_id: str | None = None,
    tenant_id: str | None = None,
    user_id: str | None = None,
    observed_seqs: list[int] | None = None,
    cancellation_token: asyncio.Event | None = None,
    request_context: RuntimeContext | None = None,
    result_model: str | None = None,
    result_budget_tokens: int | None = None,
    turn_budget_checkpoint: Mapping[str, int | bool] | None = None,
    arguments_from_user: bool = False,
) -> ToolRuntimeContext:
    """Project agent/request state into the strict tool-facing contract.

    ``arguments_from_user`` marks a call whose arguments the user gave or reviewed directly (a direct tool run, an
    artifact action) rather than a model choosing them.
    """

    call_id = _exact_id(call_id, "call_id")
    parent_call_id = _optional_exact_id(parent_call_id, "parent_call_id")
    root_call_id = _optional_exact_id(root_call_id, "root_call_id")
    conversation_id = _optional_exact_id(conversation_id, "conversation_id")
    message_id = _optional_exact_id(message_id, "message_id")
    agent_id = _optional_exact_id(agent_id, "agent_id")
    tenant_id = _optional_exact_id(tenant_id, "tenant_id")
    user_id = _optional_exact_id(user_id, "user_id")
    result_model = _optional_exact_id(result_model, "result_model")
    if (result_model is None) != (result_budget_tokens is None):
        raise ValueError("result_model and result_budget_tokens must be supplied together")
    if result_budget_tokens is not None and (type(result_budget_tokens) is not int or result_budget_tokens <= 0):
        raise ValueError("result_budget_tokens must be a positive integer")
    resources, client, budget_context, memory_policy, memory_enabled = _project_request_context(request_context)
    background_task_id = _optional_exact_id(
        request_context.background_task_id if request_context is not None else None,
        "background_task_id",
    )
    if turn_budget_checkpoint is not None and (
        not isinstance(turn_budget_checkpoint, Mapping)
        or any(
            not isinstance(key, str) or type(value) not in {int, bool} for key, value in turn_budget_checkpoint.items()
        )
    ):
        raise ValueError("turn_budget_checkpoint must contain exact scalar counters")
    return ToolRuntimeContext(
        execution=ToolExecutionContext(
            call_id=call_id,
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            result_model=result_model,
            result_budget_tokens=result_budget_tokens,
            background_task_id=background_task_id,
            turn_budget_checkpoint=(
                MappingProxyType(dict(turn_budget_checkpoint)) if turn_budget_checkpoint is not None else None
            ),
            arguments_from_user=arguments_from_user,
        ),
        memory_policy=memory_policy,
        memory_enabled=memory_enabled,
        chat_search_enabled=request_context.chat_search_enabled if request_context is not None else False,
        conversation=ToolConversationContext(
            conversation_id=conversation_id,
            message_id=message_id,
            history=tuple(MappingProxyType(item) for item in (conversation_history or [])),
        ),
        identity=_principal_context(
            agent_id=agent_id if agent_id is not None else get_agent_id(),
            tenant_id=tenant_id if tenant_id is not None else get_tenant_id(),
            user_id=user_id if user_id is not None else get_user_id(),
        ),
        resources=resources,
        client=client,
        budget_context=budget_context,
        observed_seqs=observed_seqs if observed_seqs is not None else [],
        mcp_runtime_cache=request_context.mcp_runtime_cache if request_context is not None else McpRuntimeCache(),
        oauth_continuation_authority=request_context.oauth_continuation_authority
        if request_context is not None
        else None,
        cancellation_token=cancellation_token,
    )


def _principal_context(*, agent_id: str | None, tenant_id: str | None, user_id: str | None) -> ToolPrincipalContext:
    """The call's identity, with the verified human details of the authenticated principal ``user_id`` names."""
    principal = get_auth_principal()
    human = principal if principal is not None and principal.user_id == user_id else None
    if human is not None and human.principal_kind != "human":
        human = None
    return ToolPrincipalContext(
        agent_id=agent_id,
        tenant_id=tenant_id,
        user_id=user_id,
        account_user_id=user_id if human is not None and human.has_personal_account else None,
        user_email=human.email if human is not None else None,
        user_display_name=human.name if human is not None else None,
    )


def _tool_artifact_authoring_scope(runtime: ToolRuntimeContext) -> ArtifactAuthoringScope | None:
    """A tool writes artifacts on behalf of the agent that called it (its parent call)."""
    execution = runtime.execution
    conversation_id = runtime.conversation.conversation_id
    if conversation_id is None or execution.parent_call_id is None or execution.root_call_id is None:
        return None
    return ArtifactAuthoringScope(
        conversation_id=conversation_id,
        agent_call_id=execution.parent_call_id,
        root_call_id=execution.root_call_id,
    )


@contextmanager
def tool_runtime_scope(runtime: ToolRuntimeContext) -> Iterator[None]:
    """Bind and reliably restore the ContextVars used by lower-level services."""

    resources = runtime.resources
    policies = runtime.client.tool_approval_policies
    interactive_token = current_interactive_client.set(runtime.client.interactive)
    agent_token = current_agent_id.set(runtime.identity.agent_id)
    conversation_token = current_conversation_id.set(runtime.conversation.conversation_id)
    try:
        with (
            bind_tool_runtime_scopes(
                knowledge_bases=list(resources.knowledge_bases) if resources.knowledge_bases is not None else None,
                knowledge_base_scope=resources.knowledge_base_scope,
                skills=list(resources.skills) if resources.skills is not None else None,
                artifacts=list(resources.artifacts) if resources.artifacts is not None else None,
                tool_approval_policies=(
                    {key: list(values) for key, values in policies.items()}
                    if isinstance(policies, Mapping)
                    else policies
                ),
                goal_mode_active=runtime.client.goal_mode_active,
            ),
            budget_context_scope(runtime.budget_context),
            eval_environment_scope(runtime.client.eval_environment),
            artifact_authoring_scope(_tool_artifact_authoring_scope(runtime)),
        ):
            yield
    finally:
        current_conversation_id.reset(conversation_token)
        current_agent_id.reset(agent_token)
        current_interactive_client.reset(interactive_token)


__all__ = [
    "ToolClientContext",
    "ToolConversationContext",
    "ToolExecutionContext",
    "ToolPrincipalContext",
    "ToolResourceScopes",
    "ToolRuntimeContext",
    "ToolRuntimeSnapshot",
    "build_tool_runtime_context",
    "require_runtime_user_id",
    "tool_runtime_scope",
]
