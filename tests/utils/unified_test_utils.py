"""
Centralized test factory and utilities for consistent test setup.

This module provides unified test utilities to ensure consistent test behavior
across the entire test suite. It eliminates duplicate test setup code and
provides standardized mocking patterns.
"""

from typing import Dict, Any, List, Optional
from framework.services import ServiceRegistry
from .mock_services import MockLLMService, NoOpStreamHandler


class MockCallTracker:
    """Simple mock call tracker for testing."""
    def __init__(self):
        self.calls = []
        self.call_count = 0
    
    def track_call(self, method_name: str, *args, **kwargs):
        """Track a method call."""
        self.calls.append({
            "method": method_name,
            "args": args,
            "kwargs": kwargs
        })
        self.call_count += 1


class TestServiceFactory:
    """
    Centralized factory for creating test services and components.
    
    This class provides standardized methods for setting up test environments
    and creating mock services with consistent behavior across all tests.
    """
    
    @staticmethod
    def setup_clean_test_environment() -> Dict[str, Any]:
        """
        Set up a completely clean test environment with fresh services.
        
        This is the recommended way to start any test that needs services.
        It ensures complete isolation between tests.
        
        Returns:
            Dict containing all registered services
        """
        # Clear any existing services for complete isolation
        ServiceRegistry.clear()
        
        # Clear agent registry if available
        try:
            from main import agent_registry
            agent_registry.clear()
        except ImportError:
            pass  # Not all tests need agent registry
        
        # Create and register standard mock services
        mock_llm = TestServiceFactory.create_mock_llm_service()
        mock_call_tracker = TestServiceFactory.create_mock_call_tracker()
        
        ServiceRegistry.register('llm_service', mock_llm)
        ServiceRegistry.register('call_tracker', mock_call_tracker)
        
        return {
            'llm_service': mock_llm,
            'call_tracker': mock_call_tracker
        }

    @staticmethod
    def setup_test_environment() -> Dict[str, Any]:
        """
        Set up standard test environment. Alias for setup_clean_test_environment.
        
        This is the standard method called by most tests for consistency.
        
        Returns:
            Dict containing all registered services
        """
        return TestServiceFactory.setup_clean_test_environment()

    @staticmethod
    def setup_minimal_test_environment() -> Dict[str, Any]:
        """
        Set up minimal test environment with only LLM service.
        
        Use this for tests that only need basic LLM functionality.
        
        Returns:
            Dict containing minimal services
        """
        ServiceRegistry.clear()
        
        mock_llm = TestServiceFactory.create_mock_llm_service()
        ServiceRegistry.register('llm_service', mock_llm)
        
        return {'llm_service': mock_llm}

    @staticmethod
    def create_mock_llm_service(
        responses: Optional[List[str]] = None,
        tool_calls_responses: Optional[List[Dict]] = None,
        errors: Optional[List[Exception]] = None
    ) -> MockLLMService:
        """
        Create a standardized mock LLM service.
        
        Args:
            responses: List of text responses to return
            tool_calls_responses: List of tool call responses
            errors: List of errors to simulate
            
        Returns:
            Configured MockLLMService instance
        """
        return MockLLMService(responses, tool_calls_responses, errors)

    @staticmethod
    def create_mock_call_tracker() -> MockCallTracker:
        """Create a standardized mock call tracker."""
        return MockCallTracker()

    @staticmethod
    def create_no_op_stream_handler() -> NoOpStreamHandler:
        """Create a no-op stream handler for testing."""
        return NoOpStreamHandler()

    @staticmethod
    def create_test_agent(
        name: str = "TestAgent",
        enable_planning: bool = False,
        enable_reasoning: bool = False, 
        enable_reflection: bool = False,
        enable_retrieval: bool = False,
        llm_service: Optional[MockLLMService] = None,
        tools: Optional[List] = None,
        **config_overrides
    ):
        """
        Create a standardized test agent with configurable capabilities.
        
        Args:
            name: Agent name
            enable_planning: Enable planning capability
            enable_reasoning: Enable reasoning capability
            enable_reflection: Enable reflection capability
            enable_retrieval: Enable retrieval capability
            llm_service: Mock LLM service (creates default if None)
            tools: List of tools to register
            **config_overrides: Additional configuration overrides
            
        Returns:
            Configured test agent
        """
        from framework.agents.base_agent import BaseAgent
        
        # Ensure clean environment
        if llm_service is None:
            services = TestServiceFactory.setup_clean_test_environment()
            llm_service = services['llm_service']
        else:
            ServiceRegistry.register("llm_service", llm_service)

        # Build agent configuration
        agent_config = {
            "name": name,
            "enable_planning": enable_planning,
            "enable_reasoning": enable_reasoning,
            "enable_reflection": enable_reflection,
            "enable_retrieval": enable_retrieval,
            **config_overrides
        }

        # Create agent
        agent = BaseAgent(llm_service=llm_service, **agent_config)

        # Register tools if provided
        if tools:
            TestServiceFactory._register_capability_tools(agent, tools)

        return agent

    @staticmethod
    def _register_capability_tools(agent, tools: List):
        """Register tools with an agent (internal helper)."""
        for tool in tools:
            if hasattr(tool, 'name'):
                agent.register_tool(tool)

    @staticmethod
    def cleanup_test_environment():
        """
        Clean up test environment - call this in test teardown.
        
        This ensures no test state leaks between tests.
        """
        ServiceRegistry.clear()
        
        try:
            from main import agent_registry
            agent_registry.clear()
        except ImportError:
            pass


class TestDataBuilders:
    """
    Builders for creating consistent test data.
    
    Use these methods to create standardized test data objects
    with realistic but predictable content.
    """
    
    @staticmethod
    def build_agent_request(
        message: str = "Test message",
        agent_id: str = "test_agent",
        conversation_id: str = "test_conversation",
        stream: bool = False,
        **kwargs
    ) -> Dict[str, Any]:
        """Build a standard agent request for testing."""
        return {
            "message": message,
            "agent_id": agent_id,
            "conversation_id": conversation_id,
            "stream": stream,
            **kwargs
        }

    @staticmethod
    def build_event_data(
        event_type: str = "message",
        content: Dict[str, Any] = None,
        metadata: Dict[str, Any] = None
    ) -> Dict[str, Any]:
        """Build standardized event data for testing."""
        return {
            "type": event_type,
            "content": content or {"message": "Test content"},
            "metadata": metadata or {"test": True}
        }

    @staticmethod
    def build_mock_response(
        text: str = "Test response",
        model: str = "gpt-4",
        tokens: int = 100
    ) -> Dict[str, Any]:
        """Build a mock LLM response for testing."""
        return {
            "choices": [{
                "message": {"content": text},
                "finish_reason": "stop"
            }],
            "model": model,
            "usage": {
                "total_tokens": tokens,
                "prompt_tokens": tokens // 2,
                "completion_tokens": tokens // 2
            }
        }


class TestAssertions:
    """
    Standardized test assertions for common patterns.
    
    These methods provide consistent assertion patterns across tests.
    """
    
    @staticmethod
    def assert_service_registered(service_name: str):
        """Assert that a service is properly registered."""
        assert ServiceRegistry.has(service_name), f"Service '{service_name}' should be registered"
        service = ServiceRegistry.get(service_name)
        assert service is not None, f"Service '{service_name}' should not be None"

    @staticmethod
    def assert_service_not_registered(service_name: str):
        """Assert that a service is not registered."""
        assert not ServiceRegistry.has(service_name), f"Service '{service_name}' should not be registered"

    @staticmethod
    def assert_mock_llm_called(mock_llm: MockLLMService, expected_calls: int = None):
        """Assert that mock LLM was called expected number of times."""
        if expected_calls is not None:
            assert mock_llm.call_count == expected_calls, f"Expected {expected_calls} LLM calls, got {mock_llm.call_count}"
        else:
            assert mock_llm.call_count > 0, "Expected at least one LLM call"

    @staticmethod
    def assert_event_structure(event: Dict[str, Any], expected_type: str = None):
        """Assert that an event has the expected structure."""
        assert "type" in event, "Event should have 'type' field"
        assert "content" in event, "Event should have 'content' field"
        
        if expected_type:
            assert event["type"] == expected_type, f"Expected event type '{expected_type}', got '{event['type']}'"


# Export main classes for easy importing
__all__ = [
    "TestServiceFactory",
    "TestDataBuilders", 
    "TestAssertions",
    "MockCallTracker"
] 