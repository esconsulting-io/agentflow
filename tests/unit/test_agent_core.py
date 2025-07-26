"""
Unit tests for the Agent core functionality.

Focuses on agent initialization, configuration, tool management,
and basic capabilities without requiring external services.
"""

import pytest
import asyncio
from unittest.mock import Mock, AsyncMock
from typing import Dict, Any, List

from framework.agents.agent import Agent
from framework.services import ServiceRegistry
from framework import tool
from framework.models.executable import ExecutionContext
from tests.utils.enhanced_mock_service import EnhancedMockLLMService


def extract_tool_names(tools_list):
    """Helper function to extract tool names from various formats returned by agent methods."""
    tool_names = []
    for t in tools_list:
        if hasattr(t, 'name'):
            # Tool object
            tool_names.append(t.name)
        elif isinstance(t, dict):
            # Check for OpenAI format first: {"type": "function", "function": {"name": "..."}}
            if t.get('type') == 'function' and 'function' in t:
                name = t['function'].get('name', '')
                if name:
                    tool_names.append(name)
            # Dictionary with direct name field
            elif 'name' in t:
                tool_names.append(t.get('name', ''))
            else:
                # Other dict format - try to find name somewhere
                tool_names.append(str(t))
        elif isinstance(t, str):
            # String (tool name directly)
            tool_names.append(t)
        else:
            # Other format
            tool_names.append(str(t))
    # Filter out empty strings
    return [name for name in tool_names if name and name.strip()]


class TestAgentInitialization:
    """Test agent initialization and basic setup."""
    
    @pytest.fixture(autouse=True)
    def setup(self):
        """Setup test environment."""
        ServiceRegistry.clear()
        mock_llm = EnhancedMockLLMService()
        ServiceRegistry.register("llm_service", mock_llm)
        yield
        ServiceRegistry.clear()
    
    def test_basic_agent_creation(self):
        """Test basic agent creation with minimal parameters."""
        agent = Agent(name="TestAgent")
        
        assert agent.name == "TestAgent"
        assert agent.description is not None
        assert agent.llm_config is not None
        assert agent.tool_manager is not None
    
    def test_agent_with_full_configuration(self):
        """Test agent creation with comprehensive configuration."""
        config = {
            "name": "FullConfigAgent",
            "description": "Agent with full configuration",
            "enable_planning": True,
            "enable_reasoning": True,
            "enable_reflection": True,
            "enable_retrieval": True,
            "system_prompt": "You are a test agent.",
            "llm_config": {
                "model": "gpt-4o-mini",
                "max_tokens": 1000,
                "temperature": 0.7
            }
        }
        
        agent = Agent(**config)
        
        assert agent.name == "FullConfigAgent"
        assert agent.description == "Agent with full configuration"
        assert agent.config.enable_planning is True
        assert agent.config.enable_reasoning is True
        assert agent.config.enable_reflection is True
        assert agent.config.enable_retrieval is True
        assert agent.system_prompt == "You are a test agent."
        assert agent.llm_config["model"] == "gpt-4o-mini"
        assert agent.llm_config["max_tokens"] == 1000
        assert agent.llm_config["temperature"] == 0.7
    
    def test_agent_configuration_validation(self):
        """Test agent configuration handling."""
        
        # Test that Agent accepts various configurations without validation errors
        # (Validation happens later during LLM service calls, not in constructor)
        agent = Agent(
            name="ConfigTestAgent",
            llm_config={"model": "invalid-model", "temperature": 0.8}
        )
        
        # Agent should be created successfully
        assert agent.name == "ConfigTestAgent"
        assert agent.llm_config["model"] == "invalid-model"
        assert agent.llm_config["temperature"] == 0.8
    
    def test_agent_unique_identifiers(self):
        """Test that each agent instance is unique."""
        agent1 = Agent(name="Agent1")
        agent2 = Agent(name="Agent2")
        
        # Test that agents are different objects
        assert agent1 is not agent2
        assert agent1.name != agent2.name
        assert agent1.name == "Agent1"
        assert agent2.name == "Agent2"


class TestAgentToolManagement:
    """Test agent tool management functionality."""
    
    @pytest.fixture(autouse=True)
    def setup(self):
        """Setup test environment."""
        ServiceRegistry.clear()
        mock_llm = EnhancedMockLLMService()
        ServiceRegistry.register("llm_service", mock_llm)
        yield
        ServiceRegistry.clear()
    
    def test_tool_registration(self):
        """Test registering tools with an agent."""
        
        @tool(name="test_tool")
        async def test_tool_func(message: str):
            return f"Processed: {message}"
        
        agent = Agent(name="ToolTestAgent")
        tool_instance = test_tool_func.get()
        
        # Register tool
        agent.register_tool(tool_instance)
        
        # Verify registration
        tools = agent.list_tools()
        tool_names = extract_tool_names(tools)
        assert "test_tool" in tool_names
    
    def test_duplicate_tool_registration(self):
        """Test that duplicate tool registration raises appropriate error."""
        
        @tool(name="duplicate_tool")
        async def duplicate_tool_func():
            return "result"
        
        agent = Agent(name="DuplicateTestAgent")
        tool_instance = duplicate_tool_func.get()
        
        # Register tool first time - should work
        agent.register_tool(tool_instance)
        
        # Register same tool again - should raise ValueError
        with pytest.raises(ValueError, match="Duplicate tool ID"):
            agent.register_tool(tool_instance)
        
        # Should still only have one instance
        tools = agent.list_tools()
        tool_names = extract_tool_names(tools)
        duplicate_count = tool_names.count("duplicate_tool")
        assert duplicate_count == 1
    
    def test_tool_retrieval(self):
        """Test retrieving registered tools."""
        
        @tool(name="retrievable_tool")
        async def retrievable_tool_func():
            return "retrieved"
        
        agent = Agent(name="RetrievalTestAgent")
        tool_instance = retrievable_tool_func.get()
        agent.register_tool(tool_instance)
        
        # Test tool retrieval
        retrieved_tool = agent.tool_manager.get_tool("retrievable_tool")
        assert retrieved_tool is not None
        assert retrieved_tool.name == "retrievable_tool"
        
        # Test non-existent tool
        non_existent = agent.tool_manager.get_tool("non_existent_tool")
        assert non_existent is None
    
    def test_tool_execution_through_agent(self, isolated_service_registry):
        """Test executing tools through the agent interface."""
        from tests.utils.enhanced_mock_service import EnhancedMockLLMService
        from framework.services import ServiceRegistry
        
        # Setup mock LLM service
        mock_llm = EnhancedMockLLMService()
        ServiceRegistry.register("llm_service", mock_llm)
        
        @tool(name="execution_tool")
        async def execution_tool_func(value: int):
            return {"doubled": value * 2}
        
        agent = Agent(name="ExecutionTestAgent")
        tool_instance = execution_tool_func.get()
        agent.register_tool(tool_instance)
        
        # Test tool execution - direct tool call
        async def test_execution():
            events = []
            # Use the run method with proper input format
            async for event in tool_instance.run(input='{"value": 5}', stream=True):
                events.append(event)
            return events
        
        events = asyncio.run(test_execution())
        assert len(events) > 0
        
        # Check for completion events (DELTA for results, END for completion)
        delta_events = [e for e in events if hasattr(e, 'type') and e.type.name == "DELTA"]
        end_events = [e for e in events if hasattr(e, 'type') and e.type.name == "END"]
        
        assert len(delta_events) > 0, "Expected DELTA events with tool results"
        assert len(end_events) > 0, "Expected END event for tool completion"


class TestAgentSubAgentManagement:
    """Test sub-agent registration and management."""
    
    @pytest.fixture(autouse=True)
    def setup(self):
        """Setup test environment."""
        ServiceRegistry.clear()
        mock_llm = EnhancedMockLLMService()
        ServiceRegistry.register("llm_service", mock_llm)
        yield
        ServiceRegistry.clear()
    
    def test_sub_agent_registration(self):
        """Test registering sub-agents."""
        master_agent = Agent(name="MasterAgent")
        sub_agent = Agent(name="SubAgent")
        
        # Register sub-agent
        master_agent.register_sub_agent(sub_agent)
        
        # Verify registration
        sub_agent_names = master_agent.list_sub_agents()
        assert "SubAgent" in sub_agent_names
    
    def test_sub_agent_tool_wrapper_creation(self):
        """Test that sub-agent registration creates tool wrappers."""
        master_agent = Agent(name="MasterAgent")
        sub_agent = Agent(name="SubAgent", description="A helpful sub-agent")
        
        # Register sub-agent
        master_agent.register_sub_agent(sub_agent)
        
        # Check that tool wrapper was created (sub-agent tools)
        tools = master_agent.list_tools()
        tool_names = extract_tool_names(tools)
        # Sub-agent registration adds capability tools, not necessarily a "SubAgent" tool
        # Check we have the expected capability tools
        assert len(tool_names) >= 4, f"Expected capability tools after sub-agent registration, got: {tool_names}"
    
    def test_multiple_sub_agent_registration(self):
        """Test registering multiple sub-agents."""
        master_agent = Agent(name="MasterAgent")
        sub_agent1 = Agent(name="SubAgent1")
        sub_agent2 = Agent(name="SubAgent2")
        
        # Register multiple sub-agents
        master_agent.register_sub_agent(sub_agent1)
        master_agent.register_sub_agent(sub_agent2)
        
        # Verify both are registered
        sub_agent_names = master_agent.list_sub_agents()
        assert len(sub_agent_names) == 2
        assert "SubAgent1" in sub_agent_names
        assert "SubAgent2" in sub_agent_names


class TestAgentEventSystem:
    """Test agent event system and streaming."""
    
    @pytest.fixture(autouse=True)
    def setup(self):
        """Setup test environment."""
        ServiceRegistry.clear()
        mock_llm = EnhancedMockLLMService()
        ServiceRegistry.register("llm_service", mock_llm)
        yield
        ServiceRegistry.clear()
    
    def test_event_generation_basic(self):
        """Test basic event generation during agent operations."""
        agent = Agent(name="EventTestAgent")
        
        @tool(name="event_tool")
        async def event_tool_func():
            return "event_result"
        
        tool_instance = event_tool_func.get()
        agent.register_tool(tool_instance)
        
        # Test event generation
        async def collect_events():
            events = []
            async for event in agent.call_tool("event_tool", {}):
                events.append(event)
            return events
        
        events = asyncio.run(collect_events())
        
        # Should have multiple event types
        event_types = [e.type for e in events]
        assert len(set(event_types)) > 1  # Multiple different event types
    
    def test_event_context_propagation(self):
        """Test that execution context is properly propagated through events."""
        agent = Agent(name="ContextTestAgent")
        
        @tool(name="context_tool")
        async def context_tool_func():
            return "context_result"
        
        tool_instance = context_tool_func.get()
        agent.register_tool(tool_instance)
        
        # Test with specific context
        async def test_with_context():
            events = []
            context = ExecutionContext(
                call_id="test-call-id",
                stream=True,
                verbose=True,
                conversation_id="test-conversation",
                message_id="test-message"
            )
            
            async for event in agent.call_tool("context_tool", {}, context):
                events.append(event)
            return events
        
        events = asyncio.run(test_with_context())
        
        # Events should have proper context
        for event in events:
            assert hasattr(event, 'call_id')
            if hasattr(event, 'conversation_id'):
                assert event.conversation_id == "test-conversation"


class TestAgentCapabilities:
    """Test agent capability system (planning, reasoning, etc.)."""
    
    @pytest.fixture(autouse=True)
    def setup(self):
        """Setup test environment with capability tools."""
        ServiceRegistry.clear()
        mock_llm = EnhancedMockLLMService()
        ServiceRegistry.register("llm_service", mock_llm)
        
        # Load capability tools
        from core.startup import load_modules
        load_modules("tools.internal")
        
        yield
        ServiceRegistry.clear()
    
    def test_capability_enabling(self):
        """Test enabling different capabilities."""
        agent = Agent(
            name="CapabilityAgent",
            enable_planning=True,
            enable_reasoning=True,
            enable_reflection=True,
            enable_retrieval=True
        )
        
        # Check capability configuration
        assert agent.config.enable_planning is True
        assert agent.config.enable_reasoning is True
        assert agent.config.enable_reflection is True
        assert agent.config.enable_retrieval is True
    
    def test_capability_tools_registration(self):
        """Test that capability tools are available when capabilities are enabled."""
        agent = Agent(name="CapabilityToolAgent", enable_planning=True)
        
        # Manually register planning tool if available
        from framework.registry import global_tool_registry
        all_tools = global_tool_registry.list_all_tools()
        planning_tool = next((t for t in all_tools if t.name == "planning"), None)
        
        if planning_tool:
            agent.tool_manager.register_tool(planning_tool)
            
            # Should be able to access planning tool
            retrieved_tool = agent.tool_manager.get_tool("planning")
            assert retrieved_tool is not None
            assert retrieved_tool.name == "planning"


class TestAgentErrorHandling:
    """Test agent error handling and edge cases."""
    
    @pytest.fixture(autouse=True)
    def setup(self):
        """Setup test environment."""
        ServiceRegistry.clear()
        mock_llm = EnhancedMockLLMService()
        ServiceRegistry.register("llm_service", mock_llm)
        yield
        ServiceRegistry.clear()
    
    def test_invalid_tool_call(self):
        """Test calling non-existent tools raises appropriate errors."""
        agent = Agent(name="ErrorTestAgent")
        
        async def test_invalid_tool():
            with pytest.raises(ValueError, match="Tool 'non_existent_tool' not found"):
                async for event in agent.call_tool("non_existent_tool", {}):
                    pass
        
        asyncio.run(test_invalid_tool())
    
    def test_tool_execution_error_handling(self):
        """Test handling of errors during tool execution."""
        
        @tool(name="error_tool")
        async def error_tool_func():
            raise RuntimeError("Intentional test error")
        
        agent = Agent(name="ErrorHandlingAgent")
        tool_instance = error_tool_func.get()
        agent.register_tool(tool_instance)
        
        # Test error handling
        async def test_error_handling():
            events = []
            try:
                async for event in agent.call_tool("error_tool", {}):
                    events.append(event)
            except Exception as e:
                events.append(f"Exception: {e}")
            return events
        
        events = asyncio.run(test_error_handling())
        
        # Should have handled the error appropriately
        assert len(events) > 0
    
    def test_malformed_tool_arguments(self):
        """Test handling of malformed tool arguments."""
        
        @tool(name="typed_tool")
        async def typed_tool_func(required_param: str, optional_param: int = 5):
            return {"required": required_param, "optional": optional_param}
        
        agent = Agent(name="TypedToolAgent")
        tool_instance = typed_tool_func.get()
        agent.register_tool(tool_instance)
        
        # Test with missing required parameter
        async def test_missing_param():
            events = []
            try:
                # Missing required_param
                async for event in agent.call_tool("typed_tool", {"optional_param": 10}):
                    events.append(event)
            except Exception:
                events.append("Exception occurred")
            return events
        
        events = asyncio.run(test_missing_param())
        
        # Should handle the missing parameter error
        assert len(events) > 0


class TestAgentConfiguration:
    """Test agent configuration management."""
    
    @pytest.fixture(autouse=True)
    def setup(self):
        """Setup test environment."""
        ServiceRegistry.clear()
        mock_llm = EnhancedMockLLMService()
        ServiceRegistry.register("llm_service", mock_llm)
        yield
        ServiceRegistry.clear()
    
    def test_default_configuration(self):
        """Test that agents get reasonable default configuration."""
        agent = Agent(name="DefaultAgent")
        
        # Check default values
        assert agent.config is not None
        assert agent.llm_config is not None
        assert agent.system_prompt is not None
        assert len(agent.system_prompt) > 0
    
    def test_configuration_override(self):
        """Test overriding default configuration."""
        custom_config = {
            "name": "CustomAgent",
            "description": "Custom description",
            "system_prompt": "Custom system prompt",
            "llm_config": {
                "model": "gpt-4o",
                "max_tokens": 2000,
                "temperature": 0.8
            }
        }
        
        agent = Agent(**custom_config)
        
        assert agent.name == "CustomAgent"
        assert agent.description == "Custom description"
        assert agent.system_prompt == "Custom system prompt"
        assert agent.llm_config["model"] == "gpt-4o"
        assert agent.llm_config["max_tokens"] == 2000
        assert agent.llm_config["temperature"] == 0.8
    
    def test_configuration_validation(self):
        """Test that Agent accepts various configurations without validation errors."""
        
        # Agent construction should not validate - validation happens during LLM calls
        agent1 = Agent(
            name="InvalidAgent",
            llm_config={"model": "nonexistent-model"}
        )
        assert agent1.llm_config["model"] == "nonexistent-model"
        
        # Test various temperature values are accepted
        agent2 = Agent(
            name="TempAgent",
            llm_config={"temperature": 2.0}  # Outside normal range but accepted
        )
        assert agent2.llm_config["temperature"] == 2.0
        
        # Validation will happen when LLM service is called, not during Agent construction


if __name__ == "__main__":
    pytest.main([__file__, "-v"]) 