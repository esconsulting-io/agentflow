"""Project request state into tool invocations and queued snapshots."""

from __future__ import annotations

import asyncio
import copy
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Mapping

from agentflow_core.budget import BudgetContext
from agentflow_core.context.tool_context import (
    get_auth_principal,
    get_knowledge_base_scope,
    get_tenant_id,
    get_user_id,
    resolve_interactive_client,
)
from agentflow_core.execution.mcp_runtime_cache import McpRuntimeCache
from agentflow_core.execution.runtime_context import (
    RETIRED_RUNTIME_CONTEXT_FIELDS,
    RuntimeContext,
    ToolClientContext,
    ToolConversationContext,
    ToolExecutionContext,
    ToolPrincipalContext,
    ToolResourceScopes,
    ToolRuntimeContext,
)
from agentflow_core.memory_policy import MemoryPolicy
from agentflow_core.observability.usage_context import get_agent_id
from agentflow_core.utils.validation import is_exact_str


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
