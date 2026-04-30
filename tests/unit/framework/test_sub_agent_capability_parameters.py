"""
Test sub-agent capability parameter handling.

Validates that sub-agents accept capability parameters without executing
actual LLM calls.
"""

import pytest

from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.decorators.sub_agent import sub_agent

# Mark all tests in this module
pytestmark = [
    pytest.mark.unit,
    pytest.mark.smoke,
]


@sub_agent(
    name="TestCapabilitySubAgent",
    description="Test sub-agent for capability parameter testing",
    parents=["MainAgent"],
    enable_reflection=False,
    enable_retrieval=False,
    enable_planning=False,
)
class CapabilitySubAgentForTest(SubAgent):
    """Test sub-agent that should accept capability parameters."""

    pass


@sub_agent(
    name="TestApprovalSubAgent",
    description="Test sub-agent for approval configuration",
    parents=["MainAgent"],
    require_approval={"timeout_seconds": 120},
)
class ApprovalSubAgentForTest(SubAgent):
    """Test sub-agent that requires approval when exposed as a tool."""

    pass


class TestSubAgentCapabilityParameters:
    """Test that sub-agents properly handle capability parameters."""

    def test_sub_agent_can_be_created(self):
        """Test that sub-agents can be instantiated with capability config."""
        sub = CapabilitySubAgentForTest()
        assert sub.name == "TestCapabilitySubAgent"
        assert sub.config.enable_planning is False
        assert sub.config.enable_retrieval is False

    def test_sub_agent_config_values(self):
        """Test that sub-agent config reflects decorator parameters."""
        sub = CapabilitySubAgentForTest()

        # These should match the decorator parameters
        assert sub.config.enable_reflection is False
        assert sub.config.enable_retrieval is False
        assert sub.config.enable_planning is False

    def test_sub_agent_tool_registration_preserves_approval_config(self):
        """Test that sub-agent tool registration reads class-level approval config."""
        parent = Agent(name="ParentAgent")
        sub = ApprovalSubAgentForTest()

        parent.register_sub_agent(sub)

        matching_tools = [tool for tool in parent.get_tools() if tool.name == sub.name]
        assert len(matching_tools) == 1
        assert matching_tools[0].approval_config is not None
        assert matching_tools[0].approval_config.enabled is True
        assert matching_tools[0].approval_config.timeout_seconds == 120

    def test_sub_agent_rejects_parent_agents_alias(self):
        """Sub-agent parent topology has exactly one spelling: parents."""
        with pytest.raises(TypeError, match="parent_agents"):

            @sub_agent(name="ParentAgentsAliasSubAgent", parent_agents=["MainAgent"])
            class ParentAgentsAliasSubAgent(SubAgent):
                pass

    def test_sub_agent_rejects_agent_alias(self):
        """The tool-scoping agent= spelling is not valid for sub-agent topology."""
        with pytest.raises(TypeError, match="agent"):

            @sub_agent(name="AgentAliasSubAgent", agent=["MainAgent"])
            class AgentAliasSubAgent(SubAgent):
                pass

    def test_sub_agent_empty_parents_clears_inherited_parent_names(self):
        """An explicit empty parents list should override inherited topology."""

        @sub_agent(name="InheritedParentSubAgent", parents=["MainAgent"])
        class InheritedParentSubAgent(SubAgent):
            pass

        @sub_agent(name="HiddenInheritedParentSubAgent", parents=[])
        class HiddenInheritedParentSubAgent(InheritedParentSubAgent):
            pass

        assert HiddenInheritedParentSubAgent._parent_agent_names == []
