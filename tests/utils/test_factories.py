"""
Test factories for creating test agents, services, and components.
"""

import asyncio
from typing import Dict, List, Any, Optional
from framework.agents.agent import Agent
from framework.services import ServiceRegistry
from framework.tools.tool import Tool
from .mock_services import MockLLMService, NoOpStreamHandler


class TestServiceFactory:
    """Factory for creating test services and agents."""
    
    @staticmethod
    def setup_test_environment():
        """Set up clean test environment."""
        # Clear any existing services
        ServiceRegistry.clear()
        
        # Create mock services
        mock_llm = TestServiceFactory.create_mock_llm_service()
        
        # Register mock services
        ServiceRegistry.register('llm_service', mock_llm)
        
        return {
            'llm_service': mock_llm
        }

    @staticmethod
    def create_mock_llm_service(responses=None, tool_calls_responses=None, errors=None):
        """Create mock LLM service."""
        return MockLLMService(responses, tool_calls_responses, errors)

    @staticmethod
    def create_no_op_stream_handler():
        """Create no-op stream handler."""
        return NoOpStreamHandler()

    @staticmethod
    def create_test_agent(name="TestAgent", enable_planning=False, enable_reasoning=False, 
                         enable_reflection=False, enable_retrieval=False, 
                         llm_service=None, tools=None, **config_overrides):
        """
        Create a test agent with mock services.
        
        Args:
            name: Agent name
            enable_planning: Enable planning capability
            enable_reasoning: Enable reasoning capability  
            enable_reflection: Enable reflection capability
            enable_retrieval: Enable retrieval capability
            llm_service: Mock LLM service (creates default if None)
            tools: List of tools to register (creates mock tools if None)
            **config_overrides: Additional config overrides
            
        Returns:
            Configured test agent
        """
        # Create mock LLM service if not provided
        if llm_service is None:
            llm_service = TestServiceFactory.create_mock_llm_service()
        
        # Register services for agent to use
        ServiceRegistry.register("llm_service", llm_service)
        
        # Create agent with test configuration
        agent = Agent(
            name=name,
            llm_service=llm_service,
            enable_planning=enable_planning,
            enable_reasoning=enable_reasoning,
            enable_reflection=enable_reflection,
            enable_retrieval=enable_retrieval,
            **config_overrides
        )
        
        # Register mock tools if provided
        if tools:
            TestServiceFactory._register_capability_tools(agent, tools)
        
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