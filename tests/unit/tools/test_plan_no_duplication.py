"""Selecting the plan producer also includes its ordinary artifact editor."""

from agentflow_core.agents.agent import Agent
from agentflow_core.bundled.agents.tool_defaults import SYSTEM_AGENT_TOOL_DEFAULTS
from agentflow_core.bundled.tools.internal import planning
from agentflow_core.bundled.tools.internal.update_artifact import update_artifact
from tests.fixtures.runtime_resources import bind_runtime_artifact_types_fixture


def test_planning_is_a_normal_assignable_tool_and_reflection_is_not_catalogued():
    from agentflow_core.tools.registry import tool_registry

    assert tool_registry.get_tool("planning") is not None
    assert tool_registry.get_tool("reflection") is None
    assert "planning" in SYSTEM_AGENT_TOOL_DEFAULTS["MainAgent"]


def test_selected_planning_tool_includes_update_artifact_tool():
    """Selecting planning also exposes update_artifact so the model can revise a draft."""
    agent = Agent(name="MainAgent", llm_service=None)
    agent.register_tool(planning.planning.get())
    agent.register_tool(update_artifact.get())
    bind_runtime_artifact_types_fixture(frozenset({"draft_plan"}))

    try:
        tool_names = {
            definition["function"]["name"] for definition in agent._resolve_selected_tool_definitions(["planning"])
        }
    finally:
        bind_runtime_artifact_types_fixture(None)

    assert {"planning", "update_artifact"} <= tool_names
