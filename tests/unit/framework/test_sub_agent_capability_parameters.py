"""
Test sub-agent capability parameter handling.

This test suite validates that sub-agents can be created with capability
parameters like enable_retrieval, enable_planning, etc.

These are configuration tests that verify the sub-agent architecture accepts
the expected parameters without executing actual LLM calls.
"""

import inspect

import pytest

# Mark all tests in this module
pytestmark = [
    pytest.mark.unit,
    pytest.mark.smoke,
]

from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.decorators.sub_agent import sub_agent


@sub_agent(
    name="TestCapabilitySubAgent",
    description="Test sub-agent for capability parameter testing",
    master_agents=["MasterAgent"],
    enable_reflection=False,
    enable_planning=False,
    enable_retrieval=False,
)
class TestCapabilitySubAgent(SubAgent):
    """Test sub-agent that should accept capability parameters."""

    pass


@sub_agent(
    name="TestApprovalSubAgent",
    description="Test sub-agent for approval configuration",
    master_agents=["MasterAgent"],
    require_approval=True,
)
class TestApprovalSubAgent(SubAgent):
    """Test sub-agent that requires approval when exposed as a tool."""

    pass


class TestSubAgentCapabilityParameters:
    """Test that sub-agents properly handle capability parameters."""

    def test_sub_agent_can_be_created(self):
        """Test that sub-agents can be instantiated with capability config."""
        sub = TestCapabilitySubAgent()
        assert sub.name == "TestCapabilitySubAgent"
        assert sub.config.enable_retrieval is False
        assert sub.config.enable_planning is False

    def test_sub_agent_do_method_signature(self):
        """Test that sub-agent _do method accepts kwargs for capability parameters."""
        sub = TestCapabilitySubAgent()

        # Check that _do method exists and accepts **kwargs
        assert hasattr(sub, "_do")
        sig = inspect.signature(sub._do)
        params = sig.parameters

        # Should have **kwargs to accept capability overrides
        has_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        assert has_kwargs, "_do method should accept **kwargs for capability parameters"

    def test_sub_agent_run_method_signature(self):
        """Test that sub-agent run method accepts kwargs."""
        sub = TestCapabilitySubAgent()

        # Check that run method exists and accepts **kwargs
        assert hasattr(sub, "run")
        sig = inspect.signature(sub.run)
        params = sig.parameters

        # Should have **kwargs to accept capability overrides
        has_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        assert has_kwargs, "run method should accept **kwargs for capability parameters"

    def test_sub_agent_has_required_attributes(self):
        """Test that sub-agent has expected attributes."""
        sub = TestCapabilitySubAgent()

        assert hasattr(sub, "name")
        assert hasattr(sub, "description")
        assert hasattr(sub, "config")
        assert hasattr(sub, "tool_manager")

        # Config should have capability flags
        assert hasattr(sub.config, "enable_retrieval")
        assert hasattr(sub.config, "enable_planning")
        assert hasattr(sub.config, "enable_reflection")

    def test_sub_agent_config_values(self):
        """Test that sub-agent config reflects decorator parameters."""
        sub = TestCapabilitySubAgent()

        # These should match the decorator parameters
        assert sub.config.enable_reflection is False
        assert sub.config.enable_planning is False
        assert sub.config.enable_retrieval is False

    def test_sub_agent_tool_registration_preserves_approval_config(self):
        """Test that sub-agent tool registration reads class-level approval config."""
        parent = Agent(name="ParentAgent")
        sub = TestApprovalSubAgent()

        parent.register_sub_agent(sub)

        matching_tools = [tool for tool in parent.get_tools() if tool.name == sub.name]
        assert len(matching_tools) == 1
        assert matching_tools[0].approval_config is not None
        assert matching_tools[0].approval_config.enabled is True


class TestSalesforceAgentSignature:
    """Test that SalesforceAgent has correct method signatures."""

    def test_salesforce_agent_can_import(self):
        """Test that SalesforceAgent can be imported."""
        from agents.salesforce_agent import SalesforceAgent

        assert SalesforceAgent is not None

    def test_salesforce_agent_has_kwargs(self):
        """Test that SalesforceAgent._do accepts **kwargs."""
        from agents.salesforce_agent import SalesforceAgent

        agent = SalesforceAgent()
        sig = inspect.signature(agent._do)
        params = sig.parameters

        # Should have **kwargs
        has_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        assert has_kwargs, "SalesforceAgent._do should accept **kwargs"
