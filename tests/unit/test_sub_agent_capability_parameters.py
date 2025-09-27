"""
Test sub-agent capability parameter handling.

This test suite specifically validates that sub-agents can properly accept
capability parameters like enable_retrieval, enable_planning, etc. without
method signature mismatches.

This addresses the regression where SalesforceAgent._do() had an incorrect
signature that didn't accept **kwargs, causing TypeError when capability
parameters were passed.
"""

import pytest

# Mark all tests in this module
pytestmark = [
    pytest.mark.slow,
    pytest.mark.smoke,
    pytest.mark.streaming,
    pytest.mark.sub_agents,
    pytest.mark.unit,
]

from framework.agents.sub_agent import SubAgent
from framework.decorators.sub_agent import sub_agent
from framework.models.executable import ExecutionContext
from framework.utils.kwargs_utils import build_call_id


@sub_agent(
    name="TestCapabilitySubAgent",
    description="Test sub-agent for capability parameter testing",
    master_agents=["MasterAgent"],
    enable_reflection=False,  # Explicitly disable reflection for testing
    enable_planning=False,    # Explicitly disable planning for testing
    enable_reasoning=False,   # Explicitly disable reasoning for testing
    enable_retrieval=False,   # Explicitly disable retrieval for testing
)
class TestCapabilitySubAgent(SubAgent):
    """Test sub-agent that should accept capability parameters but ignore overrides."""

    pass


class TestSubAgentCapabilityParameters:
    """Test that sub-agents properly handle capability parameters."""

    @pytest.mark.asyncio
    async def test_sub_agent_accepts_capability_parameters(self):
        """Test that sub-agents can accept enable_retrieval and other capability parameters."""
        # Create test sub-agent
        sub_agent = TestCapabilitySubAgent()

        # Create execution context
        context = ExecutionContext(
            call_id=build_call_id("test"),
            parent_call_id=None,
            root_call_id=None,
            stream=True,
            verbose=True,
            conversation_id=build_call_id("test"),
            message_id=build_call_id("test"),
            conversation_history=[],
        )

        # Test that _do() method accepts capability parameters without error
        try:
            events = []
            async for event in sub_agent._do(
                input="Test message",
                context=context,
                enable_retrieval=True,
                enable_planning=False,
                enable_reasoning=True,
                enable_reflection=False,
            ):
                events.append(event)

            # If we get here without exception, the signature is correct
            assert True, "Sub-agent should accept capability parameters"

        except TypeError as e:
            if "unexpected keyword argument" in str(e):
                pytest.fail(f"Sub-agent _do() method has incorrect signature: {e}")
            else:
                # Re-raise if it's a different TypeError
                raise

    @pytest.mark.asyncio
    async def test_sub_agent_ignores_capability_overrides(self):
        """Test that sub-agent ignores capability overrides and uses its configured defaults."""
        # Create test sub-agent with all capabilities disabled
        sub_agent = TestCapabilitySubAgent()
        
        # Verify initial configuration has all capabilities disabled
        assert sub_agent.config.enable_reflection is False
        assert sub_agent.config.enable_planning is False
        assert sub_agent.config.enable_reasoning is False
        assert sub_agent.config.enable_retrieval is False
        
        # Create execution context
        context = ExecutionContext(
            call_id=build_call_id("test"),
            parent_call_id=None,
            root_call_id=None,
            stream=True,
            verbose=True,
            conversation_id=build_call_id("test"),
            message_id=build_call_id("test"),
            conversation_history=[],
        )
        
        # Call _do() with capability overrides that would enable all capabilities
        events = []
        async for event in sub_agent._do(
            input="Test message", 
            context=context,
            enable_retrieval=True,      # Try to override
            enable_planning=True,       # Try to override
            enable_reasoning=True,      # Try to override
            enable_reflection=True,     # Try to override
        ):
            events.append(event)
        
        # After the call, the sub-agent config should remain unchanged
        # (capability overrides should be ignored)
        assert sub_agent.config.enable_reflection is False, "Reflection should remain disabled"
        assert sub_agent.config.enable_planning is False, "Planning should remain disabled"
        assert sub_agent.config.enable_reasoning is False, "Reasoning should remain disabled"
        assert sub_agent.config.enable_retrieval is False, "Retrieval should remain disabled"

    @pytest.mark.asyncio
    async def test_sub_agent_run_with_capability_overrides(self):
        """Test that sub-agent run() method accepts capability overrides."""
        sub_agent = TestCapabilitySubAgent()

        try:
            events = []
            async for event in sub_agent.run(
                input="Test with capability overrides",
                stream=True,
                verbose=True,
                enable_retrieval=True,
                enable_planning=False,
                enable_reasoning=True,
                enable_reflection=False,
            ):
                events.append(event)

            # If we get here, the run() method properly handles capability overrides
            assert True, "Sub-agent run() should accept capability overrides"

        except TypeError as e:
            if "unexpected keyword argument" in str(e):
                pytest.fail(
                    f"Sub-agent run() method doesn't handle capability overrides: {e}"
                )
            else:
                raise

    @pytest.mark.asyncio
    async def test_salesforce_agent_capability_parameters(self):
        """Specific test for SalesforceAgent capability parameter handling."""
        # Import the actual SalesforceAgent
        from agents.salesforce_agent import SalesforceAgent

        salesforce_agent = SalesforceAgent()

        context = ExecutionContext(
            call_id=build_call_id("test"),
            parent_call_id=None,
            root_call_id=None,
            stream=True,
            verbose=True,
            conversation_id=build_call_id("test"),
            message_id=build_call_id("test"),
            conversation_history=[],
        )

        # This should not raise TypeError: unexpected keyword argument 'enable_retrieval'
        try:
            events = []
            async for event in salesforce_agent._do(
                input="Test SalesforceAgent with capabilities",
                context=context,
                enable_retrieval=True,
                enable_planning=False,
                enable_reasoning=True,
                enable_reflection=False,
            ):
                events.append(event)

            # If we reach here, the signature issue is fixed
            assert True, "SalesforceAgent should accept capability parameters"

        except TypeError as e:
            if "unexpected keyword argument" in str(e) and "enable_" in str(e):
                pytest.fail(f"SalesforceAgent still has signature issue: {e}")
            else:
                # Other errors are acceptable (missing tools, credentials, etc.)
                pass

    @pytest.mark.asyncio
    async def test_all_sub_agents_have_compatible_signatures(self):
        """Test that all registered sub-agents have compatible _do() signatures."""
        # Clear registries first
        from framework.registry import global_tool_registry
        from framework.services import ServiceRegistry

        global_tool_registry.clear()
        ServiceRegistry.clear()

        # Import the main agent registry
        from main import agent_registry

        # Clear the agent registry
        agent_registry._agents.clear()
        agent_registry._name_to_id.clear()

        # Import agent modules to trigger decorators
        import agents.master_agent
        import agents.salesforce_agent

        # Manually register master agent first (required for sub-agent registration)
        master_agent_instance = agents.master_agent.MasterAgent()
        agent_registry.register(master_agent_instance)

        # Process pending sub-agent registrations
        from framework.registry import process_pending_sub_agent_registrations

        process_pending_sub_agent_registrations(agent_registry)

        # Get all agents and check sub-agents
        all_agents = agent_registry.list_all()
        sub_agents = []

        for agent_id, agent in all_agents:
            if isinstance(agent, SubAgent):
                sub_agents.append(agent)
            # Also check master agent's sub-agents
            elif hasattr(agent, "get_sub_agents"):
                master_sub_agents = agent.get_sub_agents()
                sub_agents.extend(master_sub_agents)

        if not sub_agents:
            pytest.skip("No sub-agents found in registry")

        # Test each sub-agent's _do() method signature
        context = ExecutionContext(
            call_id=build_call_id("test"),
            parent_call_id=None,
            root_call_id=None,
            stream=True,
            verbose=True,
            conversation_id=build_call_id("test"),
            message_id=build_call_id("test"),
            conversation_history=[],
        )

        signature_errors = []

        for sub_agent in sub_agents:
            try:
                # Test with a minimal event collection
                event_count = 0
                async for event in sub_agent._do(
                    input="Signature test",
                    context=context,
                    enable_retrieval=False,
                    enable_planning=False,
                    enable_reasoning=False,
                    enable_reflection=False,
                ):
                    event_count += 1
                    if event_count > 5:  # Limit events to avoid long-running tests
                        break

            except TypeError as e:
                if "unexpected keyword argument" in str(e) and "enable_" in str(e):
                    signature_errors.append(f"{sub_agent.name}: {e}")
                # Other errors are acceptable for this signature test

        if signature_errors:
            pytest.fail(
                "Sub-agents with signature issues:\n" + "\n".join(signature_errors)
            )
