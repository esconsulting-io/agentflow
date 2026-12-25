"""Bundled agent content registration for the default installation."""

from agentflow_core.agents.agent_factory import AgentFactory
from agentflow_core.agents.discovery import discover_agent_implementations
from agentflow_core.bundled.agents.tool_defaults import register_system_agent_tool_defaults
from agentflow_core.integrations.manifests import register_integration_manifest_bindings
from agentflow_core.provider_catalog.integrations import IntegrationAgentBinding, get_integration_manifest


def register_agent_implementations() -> None:
    """Register decorated implementations declared by this content package."""
    for agent_name, agent_class in discover_agent_implementations(__name__).items():
        AgentFactory.register_implementation(agent_name, agent_class)
    register_system_agent_tool_defaults()
    slack_binding = IntegrationAgentBinding(agent_name="SlackAgent", binding_type="sub_agent")
    if slack_binding not in get_integration_manifest("slack_agent").agent_bindings:
        register_integration_manifest_bindings("slack_agent", agent_bindings=(slack_binding,))


__all__ = ["register_agent_implementations"]
