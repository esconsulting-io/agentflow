"""
Test sub-agent capability parameter handling.

This test suite validates that sub-agents can be created with capability
parameters like enable_retrieval, enable_planning, etc.

These are configuration tests that verify the sub-agent architecture accepts
the expected parameters without executing actual LLM calls.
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
    parent_agents=["MasterAgent"],
    enable_reflection=False,
    enable_planning=False,
    enable_retrieval=False,
)
class CapabilitySubAgentForTest(SubAgent):
    """Test sub-agent that should accept capability parameters."""

    pass


@sub_agent(
    name="TestApprovalSubAgent",
    description="Test sub-agent for approval configuration",
    parent_agents=["MasterAgent"],
    require_approval=True,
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
        assert sub.config.enable_retrieval is False
        assert sub.config.enable_planning is False

    def test_sub_agent_config_values(self):
        """Test that sub-agent config reflects decorator parameters."""
        sub = CapabilitySubAgentForTest()

        # These should match the decorator parameters
        assert sub.config.enable_reflection is False
        assert sub.config.enable_planning is False
        assert sub.config.enable_retrieval is False

    def test_sub_agent_tool_registration_preserves_approval_config(self):
        """Test that sub-agent tool registration reads class-level approval config."""
        parent = Agent(name="ParentAgent")
        sub = ApprovalSubAgentForTest()

        parent.register_sub_agent(sub)

        matching_tools = [tool for tool in parent.get_tools() if tool.name == sub.name]
        assert len(matching_tools) == 1
        assert matching_tools[0].approval_config is not None
        assert matching_tools[0].approval_config.enabled is True
