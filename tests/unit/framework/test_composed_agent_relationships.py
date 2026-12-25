"""Code-defined topology must fail before convergence can persist an unloadable graph."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agentflow_core.agents.agent import Agent
from agentflow_core.agents.agent_factory import AgentFactory
from agentflow_core.agents.sub_agent import SubAgent
from agentflow_core.bootstrap.composition import composed_agent_relationships, validate_composition
from agentflow_core.bootstrap.tenant_bootstrap import _sync_relationships
from agentflow_core.extensions import contributions
from agentflow_core.extensions.contributions import ExtensionContributionRegistry


class FirstChild(SubAgent):
    _sub_agent_definition = replace(SubAgent._sub_agent_definition, parents=("SecondChild",))


class SecondChild(SubAgent):
    _sub_agent_definition = replace(SubAgent._sub_agent_definition, parents=("FirstChild",))


@pytest.mark.parametrize("extension_edge", [False, True])
async def test_cyclic_composition_is_refused_before_relationship_database_access(monkeypatch, extension_edge):
    registry = ExtensionContributionRegistry()
    monkeypatch.setattr(contributions, "extension_contribution_registry", registry)
    implementations = {"FirstChild": FirstChild, "SecondChild": SecondChild}
    if extension_edge:

        class AddedChild(SubAgent):
            _sub_agent_definition = replace(SubAgent._sub_agent_definition, parents=())

        implementations["SecondChild"] = AddedChild
        registry.register_agent_relationship_defaults("FirstChild", ["SecondChild"])
    monkeypatch.setattr(AgentFactory, "list_implementations", lambda: implementations)
    with pytest.raises(ValueError, match="cycle"):
        validate_composition(implementations)
    database = SimpleNamespace(async_session_factory=Mock(side_effect=AssertionError("database accessed")))
    with pytest.raises(ValueError, match="cycle"):
        await _sync_relationships(database)
    database.async_session_factory.assert_not_called()


def test_excluded_cycle_edge_allows_multiple_nondefault_roots(monkeypatch):
    registry = ExtensionContributionRegistry()
    monkeypatch.setattr(contributions, "extension_contribution_registry", registry)
    registry.register_agent_relationship_defaults("FirstChild", (), excluded_child_agent_names=("SecondChild",))
    registry.register_agent_relationship_defaults("Analyst", ["SecondChild"])
    registry.register_agent_relationship_defaults("Planner", ["SecondChild"])
    graph = composed_agent_relationships(
        {"Analyst": Agent, "Planner": Agent, "FirstChild": FirstChild, "SecondChild": SecondChild}
    )
    assert graph == {
        "Analyst": {"SecondChild"},
        "Planner": {"SecondChild"},
        "SecondChild": {"FirstChild"},
        "FirstChild": set(),
    }


async def test_code_defined_root_is_refused_as_child_before_database_access(monkeypatch):
    registry = ExtensionContributionRegistry()
    monkeypatch.setattr(contributions, "extension_contribution_registry", registry)
    registry.register_agent_relationship_defaults("Analyst", ["Planner"])
    implementations = {"Analyst": Agent, "Planner": Agent}
    monkeypatch.setattr(AgentFactory, "list_implementations", lambda: implementations)
    database = SimpleNamespace(async_session_factory=Mock(side_effect=AssertionError("database accessed")))
    with pytest.raises(ValueError, match="cannot be assigned as sub-agents"):
        await _sync_relationships(database)
    database.async_session_factory.assert_not_called()
