"""Validation of the composed code-defined registries.

Built-in and extension registrations reference each other by name: sub-agent parents, default tool, skill and
artifact grants, relationship defaults and exclusions, resource policies, streaming tags, integration bindings and
the agent targets of prompt blocks and KB templates.
Every entry point that serves or converges a tenant validates the composition once, before any tenant write, so a
reference to an agent, tool, skill or artifact type that is not registered fails there instead of being dropped.
"""

from collections.abc import Mapping

from framework.agents.configuration_errors import AgentNotAssignableError
from framework.agents.sub_agent import SubAgent


def _validate_sub_agent_parents(registered_agents: Mapping[str, type]) -> None:
    unknown_parents_by_child = {
        name: sorted(set(cls._sub_agent_definition.parents) - set(registered_agents))
        for name, cls in registered_agents.items()
        if issubclass(cls, SubAgent) and set(cls._sub_agent_definition.parents) - set(registered_agents)
    }
    if unknown_parents_by_child:
        raise ValueError(
            "Sub-agents declare unregistered parent agents: " + str(dict(sorted(unknown_parents_by_child.items())))
        )


def composed_agent_relationships(registered_agents: Mapping[str, type]) -> dict[str, set[str]]:
    """Resolve the declared graph once, refusing topology that the factory cannot load."""
    from framework.extensions.contributions import extension_contribution_registry

    _validate_sub_agent_parents(registered_agents)
    extension_contribution_registry.validate_agent_relationship_defaults(registered_agent_names=registered_agents)
    children: dict[str, set[str]] = {}
    for name, cls in registered_agents.items():
        if issubclass(cls, SubAgent):
            for parent in cls._sub_agent_definition.parents:
                children.setdefault(parent, set()).add(name)
    for parent, additions in extension_contribution_registry.agent_relationship_defaults().items():
        children.setdefault(parent, set()).update(additions)
    for parent, exclusions in extension_contribution_registry.agent_relationship_exclusions().items():
        if parent in children:
            children[parent].difference_update(exclusions)

    invalid_children = sorted(
        {child for names in children.values() for child in names if not issubclass(registered_agents[child], SubAgent)}
    )
    if invalid_children:
        raise AgentNotAssignableError(f"Agents cannot be assigned as sub-agents: {invalid_children}")

    incoming = dict.fromkeys(registered_agents, 0)
    for child_names in children.values():
        for child in child_names:
            incoming[child] += 1
    ready = [name for name, count in incoming.items() if count == 0]
    while ready:
        parent = ready.pop()
        for child in children.get(parent, ()):
            incoming[child] -= 1
            if incoming[child] == 0:
                ready.append(child)
    blocked = sorted(name for name, count in incoming.items() if count)
    if blocked:
        raise ValueError(f"Agent relationship graph contains a cycle; blocked agents: {blocked}")
    return children


def validate_composition(registered_agents: Mapping[str, type]) -> None:
    """Raise when a code-defined registration references an agent, tool, skill or artifact type that is not registered.

    Requires agent implementations, configured extensions and tool modules to be loaded.
    """
    from framework.artifacts.defaults import load_artifact_defaults
    from framework.content_validation import validate_content_targeting
    from framework.extensions.contributions import extension_contribution_registry
    from framework.integrations.manifests import validate_integration_manifest_agent_bindings
    from framework.integrations.probes import validate_integration_probe_bindings
    from framework.registry import tool_registry
    from framework.skills.defaults import load_skill_defaults
    from framework.streaming.artifact_parsers import UI_COMPONENT_TAGS, UNBUFFERED_UI_COMPONENT_TAGS
    from framework.workers.scheduled_job_handlers import get_scheduled_job_specs

    composed_agent_relationships(registered_agents)
    registered_tool_names = {tool.name for tool in tool_registry.list_all_tools()}
    validate_integration_manifest_agent_bindings(registered_agents.keys())
    extension_contribution_registry.validate_agent_tool_defaults(
        registered_agent_names=registered_agents,
        registered_tool_names=registered_tool_names,
    )
    artifact_defaults = load_artifact_defaults()
    extension_contribution_registry.validate_resource_policies(
        agent_names=registered_agents,
        skill_names={default.name for default in load_skill_defaults()},
        artifact_names={default.name for default in artifact_defaults},
    )
    extension_contribution_registry.validate_agent_artifact_defaults(
        registered_agent_names=registered_agents,
        registered_artifact_names={default.name for default in artifact_defaults},
    )
    extension_contribution_registry.validate_streaming_tags(
        reserved_tags={default.name for default in artifact_defaults}
        | UI_COMPONENT_TAGS
        | UNBUFFERED_UI_COMPONENT_TAGS,
    )
    get_scheduled_job_specs()
    validate_integration_probe_bindings()
    validate_content_targeting(registered_agents.keys())
