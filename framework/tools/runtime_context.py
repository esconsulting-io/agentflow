"""Typed, framework-injected context for code-defined tools."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
import copy
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Iterator, Mapping

from framework.artifacts.child_drafts import ArtifactAuthoringScope, artifact_authoring_scope
from framework.budget import BudgetContext, budget_context_scope
from framework.context.tool_context import (
    current_agent_id,
    current_conversation_id,
    current_interactive_client,
    current_request_cache,
    get_agent_id,
    get_auth_principal,
    get_knowledge_base_scope,
    get_tenant_id,
    get_user_id,
    resolve_interactive_client,
)
from framework.evals.context import eval_environment_scope
from framework.exceptions import ToolError
from framework.execution.runtime_context import RuntimeContext
from framework.goals.outbound_actions import GoalAutonomy
from framework.knowledge.scope_policy import KnowledgeBaseScopeProjection
from framework.models.approval_models import ToolApprovalEvidence
from framework.models.memory_policy import MemoryPolicy


@dataclass(frozen=True, slots=True)
class ToolExecutionContext:
    """Stable call coordinates for one tool invocation."""

    call_id: str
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


@dataclass(frozen=True, slots=True)
class ToolConversationContext:
    """Conversation coordinates and the visible history at dispatch time."""

    conversation_id: str | None = None
    message_id: str | None = None
    history: tuple[Mapping[str, Any], ...] = ()


@dataclass(frozen=True, slots=True)
class ToolPrincipalContext:
    """Authenticated tenant, user, and executing-agent identity."""

    agent_id: str | None = None
    tenant_id: str | None = None
    user_id: str | None = None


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
    goal_mode_active: bool = False
    goal_unattended: bool = False
    goal_autonomy: GoalAutonomy | None = None
    artifact_viewer_id: str | None = None
    browser_location: Mapping[str, Any] | None = None
    tool_approval_policies: str | Mapping[str, tuple[str, ...]] | None = None
    owner_pre_authorized_tools: tuple[str, ...] = ()
    mcp_use_user_credential: bool = False
    eval_environment: str | None = None
    eval_tool_mocks: list[dict[str, Any]] = field(default_factory=list)
    timezone: str | None = None
    """The requesting user's IANA timezone (``RuntimeContext.user_timezone``); None for runs that sent none."""


@dataclass(frozen=True, slots=True)
class ToolRuntimeContext:
    """The only hidden dependency-injection contract exposed to tool functions."""

    execution: ToolExecutionContext
    conversation: ToolConversationContext = field(default_factory=ToolConversationContext)
    identity: ToolPrincipalContext = field(default_factory=ToolPrincipalContext)
    resources: ToolResourceScopes = field(default_factory=ToolResourceScopes)
    client: ToolClientContext = field(default_factory=ToolClientContext)
    budget_context: BudgetContext | None = None
    # The agent's resolved memory policy; the agent default when the request carries none.
    memory_policy: MemoryPolicy = field(default_factory=MemoryPolicy)
    cancellation_token: asyncio.Event | None = field(default=None, repr=False)
    # Seqs of conversation rows this call consumed but did not write (``message_parent``
    # consuming the parent's injected reply inline). Executor-owned and never part of the
    # result: the dispatching executor orders the context's later writes after them.
    consumed_seqs: list[int] = field(default_factory=list, repr=False, compare=False)


@dataclass(frozen=True, slots=True)
class ToolRuntimeSnapshot:
    """Serializable, non-secret runtime state for queued tool execution."""

    resources: ToolResourceScopes = field(default_factory=ToolResourceScopes)
    client: ToolClientContext = field(default_factory=ToolClientContext)
    budget_context: BudgetContext | None = None
    memory_policy: MemoryPolicy | None = None

    @classmethod
    def from_request_context(
        cls,
        request: RuntimeContext | None,
        *,
        mcp_use_user_credential: bool = False,
    ) -> ToolRuntimeSnapshot:
        resources, client, budget_context, memory_policy = _project_request_context(
            request,
            mcp_use_user_credential=mcp_use_user_credential,
        )
        return cls(resources=resources, client=client, budget_context=budget_context, memory_policy=memory_policy)

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any] | None) -> ToolRuntimeSnapshot:
        if payload is None:
            raise ValueError("tool_runtime is required")
        if not isinstance(payload, Mapping):
            raise ValueError("tool_runtime must be an object when provided")
        non_string_keys = [key for key in payload if not isinstance(key, str)]
        if non_string_keys:
            raise ValueError("tool_runtime field names must be strings")
        unknown = sorted(set(payload) - _TOOL_RUNTIME_SNAPSHOT_FIELDS)
        if unknown:
            raise ValueError(f"Unexpected tool_runtime fields: {', '.join(unknown)}")
        raw_payload = dict(payload)
        mcp_use_user_credential = raw_payload.pop("mcp_use_user_credential", False)
        return cls.from_request_context(
            RuntimeContext.from_payload(raw_payload),
            mcp_use_user_credential=mcp_use_user_credential,
        )

    def to_payload(self) -> dict[str, Any]:
        payload = self.to_request_context().to_payload()
        if self.client.mcp_use_user_credential:
            payload["mcp_use_user_credential"] = True
        return payload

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
            eval_environment=self.client.eval_environment,
            eval_tool_mocks=copy.deepcopy(self.client.eval_tool_mocks),
            goal_mode_active=self.client.goal_mode_active,
            goal_unattended=self.client.goal_unattended,
            goal_autonomy=self.client.goal_autonomy,
            artifact_viewer_id=self.client.artifact_viewer_id,
            browser_location=(
                copy.deepcopy(dict(self.client.browser_location)) if self.client.browser_location is not None else None
            ),
            tool_approval_policies=(
                {key: list(values) for key, values in policies.items()} if isinstance(policies, Mapping) else policies
            ),
            user_timezone=self.client.timezone,
            owner_pre_authorized_tools=(
                list(self.client.owner_pre_authorized_tools) if self.client.owner_pre_authorized_tools else None
            ),
            budget_context=self.budget_context,
            memory_policy=self.memory_policy.model_dump() if self.memory_policy is not None else None,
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
        "eval_environment",
        "eval_tool_mocks",
        "goal_mode_active",
        "goal_unattended",
        "goal_autonomy",
        "browser_location",
        "artifact_viewer_id",
        "tool_approval_policies",
        "user_timezone",
        "owner_pre_authorized_tools",
        "budget_context",
        "memory_policy",
        "mcp_use_user_credential",
    }
)


def _optional_exact_id(value: str | None, field_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value or value.strip() != value:
        raise ValueError(f"tool runtime {field_name} must be a non-empty exact string when provided")
    return value


def _exact_id(value: str, field_name: str) -> str:
    validated = _optional_exact_id(value, field_name)
    if validated is None:
        raise ValueError(f"tool runtime {field_name} is required")
    return validated


def is_tool_runtime_annotation(annotation: Any) -> bool:
    return annotation is ToolRuntimeContext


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
    *,
    mcp_use_user_credential: bool = False,
) -> tuple[ToolResourceScopes, ToolClientContext, BudgetContext | None, MemoryPolicy | None]:
    if type(mcp_use_user_credential) is not bool:
        raise ValueError("tool runtime mcp_use_user_credential must be a boolean")
    request = request_context.copy() if request_context is not None else RuntimeContext()
    browser_location = (
        MappingProxyType(copy.deepcopy(request.browser_location)) if request.browser_location is not None else None
    )
    approval_policies: str | Mapping[str, tuple[str, ...]] | None
    if isinstance(request.tool_approval_policies, dict):
        approval_policies = MappingProxyType(
            {key: tuple(values) for key, values in request.tool_approval_policies.items()}
        )
    else:
        approval_policies = request.tool_approval_policies
    principal = get_auth_principal()
    principal_type = None
    if principal is not None:
        principal_type = "internal_proxy" if principal.token_use == "internal_proxy" else principal.principal_type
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
                principal_type=principal_type,
                automated=request.automated,
                origin_type=request.origin_type,
                requested_interactive=request.interactive_client,
            ),
            automated=request.automated,
            origin_type=request.origin_type,
            eval_environment=request.eval_environment,
            eval_tool_mocks=copy.deepcopy(request.eval_tool_mocks),
            goal_mode_active=request.goal_mode_active,
            goal_unattended=request.goal_unattended,
            goal_autonomy=request.goal_autonomy,
            browser_location=browser_location,
            artifact_viewer_id=request.artifact_viewer_id,
            tool_approval_policies=approval_policies,
            owner_pre_authorized_tools=tuple(request.owner_pre_authorized_tools or ()),
            mcp_use_user_credential=mcp_use_user_credential,
            timezone=request.user_timezone,
        ),
        request.budget_context,
        MemoryPolicy.model_validate(request.memory_policy) if request.memory_policy is not None else None,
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
    cancellation_token: asyncio.Event | None = None,
    request_context: RuntimeContext | None = None,
    mcp_use_user_credential: bool = False,
    result_model: str | None = None,
    result_budget_tokens: int | None = None,
    consumed_seqs: list[int] | None = None,
    turn_budget_checkpoint: Mapping[str, int | bool] | None = None,
) -> ToolRuntimeContext:
    """Project agent/request state into the strict tool-facing contract."""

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
    resources, client, budget_context, memory_policy = _project_request_context(
        request_context,
        mcp_use_user_credential=mcp_use_user_credential,
    )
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
        ),
        conversation=ToolConversationContext(
            conversation_id=conversation_id,
            message_id=message_id,
            history=tuple(MappingProxyType(item) for item in (conversation_history or [])),
        ),
        identity=ToolPrincipalContext(
            agent_id=agent_id if agent_id is not None else get_agent_id(),
            tenant_id=tenant_id if tenant_id is not None else get_tenant_id(),
            user_id=user_id if user_id is not None else get_user_id(),
        ),
        resources=resources,
        client=client,
        budget_context=budget_context,
        memory_policy=memory_policy if memory_policy is not None else MemoryPolicy(),
        cancellation_token=cancellation_token,
        consumed_seqs=consumed_seqs if consumed_seqs is not None else [],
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

    original_request_cache = current_request_cache.get()
    request_cache = original_request_cache if original_request_cache is not None else {}
    scoped_keys = frozenset(
        {
            "scoped_knowledge_bases",
            "knowledge_base_scope_authority",
            "scoped_skills",
            "scoped_artifacts",
            "tool_approval_policies",
            "goal_mode_active",
        }
    )
    original_scoped_values = {key: (key in request_cache, request_cache.get(key)) for key in scoped_keys}
    for key in scoped_keys:
        request_cache.pop(key, None)
    if runtime.resources.knowledge_bases is not None:
        request_cache["scoped_knowledge_bases"] = list(runtime.resources.knowledge_bases)
    if runtime.resources.knowledge_base_scope is not None:
        request_cache["knowledge_base_scope_authority"] = runtime.resources.knowledge_base_scope
    if runtime.resources.skills is not None:
        request_cache["scoped_skills"] = list(runtime.resources.skills)
    if runtime.resources.artifacts is not None:
        request_cache["scoped_artifacts"] = list(runtime.resources.artifacts)
    policies = runtime.client.tool_approval_policies
    if policies is not None:
        request_cache["tool_approval_policies"] = (
            {key: list(values) for key, values in policies.items()} if isinstance(policies, Mapping) else policies
        )

    request_cache["goal_mode_active"] = runtime.client.goal_mode_active
    cache_token = current_request_cache.set(request_cache)
    interactive_token = current_interactive_client.set(runtime.client.interactive)
    agent_token = current_agent_id.set(runtime.identity.agent_id)
    conversation_token = current_conversation_id.set(runtime.conversation.conversation_id)
    try:
        with (
            budget_context_scope(runtime.budget_context),
            eval_environment_scope(runtime.client.eval_environment),
            artifact_authoring_scope(_tool_artifact_authoring_scope(runtime)),
        ):
            yield
    finally:
        for key, (was_present, value) in original_scoped_values.items():
            if was_present:
                request_cache[key] = value
            else:
                request_cache.pop(key, None)
        current_conversation_id.reset(conversation_token)
        current_agent_id.reset(agent_token)
        current_interactive_client.reset(interactive_token)
        current_request_cache.reset(cache_token)


__all__ = [
    "ToolClientContext",
    "ToolConversationContext",
    "ToolExecutionContext",
    "ToolPrincipalContext",
    "ToolResourceScopes",
    "ToolRuntimeContext",
    "ToolRuntimeSnapshot",
    "build_tool_runtime_context",
    "is_tool_runtime_annotation",
    "require_runtime_user_id",
    "tool_runtime_scope",
]
