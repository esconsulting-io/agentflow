"""
Testing utilities for the agentflow framework.

This module provides comprehensive testing infrastructure including:
- Mock services that intelligently replicate real service behavior
- Test factories for creating agents, tools, and test data
- Custom assertions for domain-specific testing
- Helper functions for common testing patterns
"""

# Import all testing utilities for easy access
from .mock_services import MockLLMService, MockCallTracker, NoOpStreamHandler
from .test_factories import TestServiceFactory, TestDataBuilders
from .test_assertions import TestAssertions
from .test_helpers import (
    quick_agent_test,
    capability_test,
    create_test_conversation_history,
    run_agent_with_timeout,
    assert_no_errors_in_chunks,
    extract_final_result
)

# Convenience function for creating calculator tools
def create_calculator_tool():
    """Create a simple calculator tool for testing."""
    return TestServiceFactory.create_calculator_tool()

# Keep backward compatibility with existing imports
from .test_utils import TestServiceFactory as LegacyTestServiceFactory

__all__ = [
    # Mock services
    'MockLLMService',
    'MockCallTracker', 
    'NoOpStreamHandler',
    
    # Factories and builders
    'TestServiceFactory',
    'TestDataBuilders',
    
    # Assertions
    'TestAssertions',
    
    # Helper functions
    'quick_agent_test',
    'capability_test',
    'create_test_conversation_history',
    'run_agent_with_timeout',
    'assert_no_errors_in_chunks',
    'extract_final_result',
    
    # Tool creation
    'create_calculator_tool',
    
    # Legacy compatibility
    'LegacyTestServiceFactory'
] 