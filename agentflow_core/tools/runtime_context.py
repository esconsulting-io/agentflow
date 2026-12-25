"""Typed, framework-injected context for code-defined tools."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator, Mapping

from agentflow_core.artifact_authoring import ArtifactAuthoringScope, artifact_authoring_scope
from agentflow_core.budget import budget_context_scope
from agentflow_core.context.tool_context import (
    bind_tool_runtime_scopes,
    current_conversation_id,
    current_interactive_client,
)
from agentflow_core.evals.context import eval_environment_scope
from agentflow_core.exceptions import ToolError
from agentflow_core.execution.runtime_context import (
    ToolClientContext,
    ToolConversationContext,
    ToolExecutionContext,
    ToolPrincipalContext,
    ToolResourceScopes,
    ToolRuntimeContext,
)
from agentflow_core.execution.tool_runtime import ToolRuntimeSnapshot, build_tool_runtime_context
from agentflow_core.observability.usage_context import current_agent_id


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
