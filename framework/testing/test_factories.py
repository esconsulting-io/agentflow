"""
Test object factories and builders for creating test data and objects.

This module provides factories for creating agents, tools, and test data
in a consistent and reusable way.
"""

import uuid
from typing import Dict, List, Any, Optional
from framework.agents.agent import Agent
from framework.services import ServiceRegistry
from framework.tools.tool import Tool
from .mock_services import MockLLMService, MockCallTracker, NoOpStreamHandler


class TestServiceFactory:
    """Factory for creating test services and components."""
    
    @staticmethod
    def setup_test_environment():
        """Initialize all required services for testing."""
        # Clear any existing services
        ServiceRegistry.clear()
        
        # Clear agent registry for clean state
        from framework.registry import agent_registry
        agent_registry.clear()
        
        # Register required services
        mock_llm = TestServiceFactory.create_mock_llm_service()
        ServiceRegistry.register('llm_service', mock_llm)
        
        mock_call_tracker = TestServiceFactory.create_mock_call_tracker()
        ServiceRegistry.register('call_tracker', mock_call_tracker)
        
        return {
            'llm_service': mock_llm,
            'call_tracker': mock_call_tracker
        }
    
    @staticmethod
    def create_mock_llm_service(responses=None, tool_calls_responses=None, errors=None):
        """Create a properly structured mock LLM service."""
        return MockLLMService(responses, tool_calls_responses, errors)
    
    @staticmethod
    def create_mock_call_tracker():
        """Create a mock call tracker."""
        return MockCallTracker()
    
    @staticmethod
    def create_no_op_stream_handler():
        """Create a no-op stream handler for testing."""
        return NoOpStreamHandler()
    
    @staticmethod
    def create_test_agent(name="TestAgent", enable_planning=False, enable_reasoning=False, 
                         enable_reflection=False, enable_retrieval=False, 
                         llm_service=None, call_tracker=None, tools=None, **config_overrides):
        """
        Create an agent for testing with configurable capabilities and tools.
        
        Args:
            name: Agent name
            enable_planning: Enable planning capability
            enable_reasoning: Enable reasoning capability  
            enable_reflection: Enable reflection capability
            enable_retrieval: Enable retrieval capability
            llm_service: Mock LLM service (creates default if None)
            call_tracker: Mock call tracker (creates default if None)
            tools: List of tool instances to register with agent
            **config_overrides: Additional configuration overrides
        
        Returns:
            Agent: Configured test agent
        """
        # Service setup
        if llm_service is None:
            llm_service = TestServiceFactory.create_mock_llm_service()
        
        if call_tracker is None:
            call_tracker = TestServiceFactory.create_mock_call_tracker()
        
        # Register services in test environment
        TestServiceFactory.setup_test_environment()
        
        ServiceRegistry.register("llm_service", llm_service)
        ServiceRegistry.register("call_tracker", call_tracker)
        
        # Build agent config with capabilities
        agent_config = {
            "name": name,
            "enable_planning": enable_planning,
            "enable_reasoning": enable_reasoning,
            "enable_reflection": enable_reflection,
            "enable_retrieval": enable_retrieval,
            **config_overrides
        }
        
        # Create agent
        agent = Agent(**agent_config)
        
        # Register tools if provided
        if tools:
            for tool in tools:
                agent.register_tool(tool)
        
        return agent
    
    @staticmethod
    def create_calculator_tool():
        """Create a simple calculator tool for testing."""
        def simple_math(a: int, b: int) -> str:
            """Add two numbers."""
            return f"{a} + {b} = {a + b}"
        
        return Tool(name="simple_math", description="Add two numbers", func=simple_math)


class TestDataBuilders:
    """Builders for creating test data structures."""
    
    @staticmethod
    def build_tool_call(tool_name: str, arguments: Dict[str, Any], call_id: Optional[str] = None) -> Dict[str, Any]:
        """Build a tool call dictionary in OpenAI format."""
        if call_id is None:
            call_id = f"call_{uuid.uuid4().hex[:8]}"
        
        return {
            "id": call_id,
            "type": "function",
            "function": {
                "name": tool_name,
                "arguments": str(arguments) if isinstance(arguments, dict) else arguments
            }
        }
    
    @staticmethod
    def build_tool_call_object(tool_name: str, arguments: Dict[str, Any], call_id: Optional[str] = None):
        """Build a tool call object (SimpleNamespace) for mock responses."""
        from types import SimpleNamespace
        import json
        
        if call_id is None:
            call_id = f"call_{uuid.uuid4().hex[:8]}"
        
        return SimpleNamespace(
            id=call_id,
            function=SimpleNamespace(
                name=tool_name,
                arguments=json.dumps(arguments) if isinstance(arguments, dict) else arguments
            )
        )
    
    @staticmethod
    def build_completion_response(content: str, tool_calls: Optional[List[Any]] = None):
        """Build a completion response in OpenAI format."""
        from types import SimpleNamespace
        
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content=content,
                        tool_calls=tool_calls
                    ),
                    finish_reason="tool_calls" if tool_calls else "stop"
                )
            ]
        )
    
    @staticmethod
    def build_conversation_history(messages: List[Dict[str, str]]) -> List[Dict[str, str]]:
        """Build a conversation history from a list of message dictionaries."""
        return [{"role": msg["role"], "content": msg["content"]} for msg in messages] 