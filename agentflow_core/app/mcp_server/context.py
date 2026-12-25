"""Request-scoped context for one agent MCP request."""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from agentflow_core.agent_mcp.exposure_service import AgentMcpExposure
from agentflow_core.app.endpoints.request_context import set_resolved_request_tool_context
from agentflow_core.context.tool_context import set_tools
from agentflow_core.database.connection import set_current_tenant
from agentflow_core.observability.usage_context import set_agent_id, set_agent_name

if TYPE_CHECKING:
    from agentflow_core.agents.agent import Agent
    from agentflow_core.identity.principal import AuthenticatedPrincipal

AGENT_MCP_SCOPE_KEY = "agentflow.agent_mcp"


@dataclass(frozen=True, slots=True)
class AgentMcpRequestContext:
    """Everything a tool call needs, resolved once by the route from the verified token and one grant lookup."""

    tenant: str
    agent_id: str
    agent: Agent
    principal: AuthenticatedPrincipal
    is_tenant_admin: bool
    exposure: AgentMcpExposure
    grant_id: str
    grant_user_id: str
    client_id: str
    resource: str
    available_tool_names: frozenset[str]
    granted_scopes: frozenset[str]


_current_agent_mcp_context: ContextVar[AgentMcpRequestContext | None] = ContextVar(
    "current_agent_mcp_context", default=None
)


def bind_agent_mcp_runtime(context: AgentMcpRequestContext) -> None:
    """(Re)bind tenant, principal, and agent ContextVars for code running on behalf of this MCP request."""

    set_current_tenant(context.tenant)
    # No credentials: the MCP access token is audience-bound to this endpoint and is never forwarded downstream.
    set_resolved_request_tool_context(
        current_user=context.principal,
        credentials=None,
        is_tenant_admin=context.is_tenant_admin,
    )
    set_agent_id(context.agent_id)
    set_agent_name(context.agent.name)
    set_tools(set(context.available_tool_names))
    _current_agent_mcp_context.set(context)


def resolve_agent_mcp_context(request: Any | None) -> AgentMcpRequestContext:
    """Find the context stashed on the ASGI scope by the route, falling back to the ContextVar."""
    scope = getattr(request, "scope", None)
    if isinstance(scope, dict):
        stashed = scope.get(AGENT_MCP_SCOPE_KEY)
        if isinstance(stashed, AgentMcpRequestContext):
            return stashed
    current = _current_agent_mcp_context.get()
    if current is None:
        raise RuntimeError("Agent MCP request context is not bound")
    return current


def current_agent_mcp_context() -> AgentMcpRequestContext | None:
    return _current_agent_mcp_context.get()
