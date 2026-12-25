"""Compose tenant tool discovery with the installation's agent registrations."""

from agentflow_core.agents.agent_factory import AgentFactory
from agentflow_core.tools.registry import tool_registry
from agentflow_core.tools.tenant_registry import TenantToolRegistry, TenantToolState


def create_tenant_tool_state() -> TenantToolState:
    return TenantToolState(ensure_agents_registered=lambda: AgentFactory.ensure_implementations_registered())


tenant_tools = TenantToolRegistry(tool_registry, create_tenant_tool_state)
