"""
Testing utilities for the agentflow framework.

This module provides comprehensive testing infrastructure including:
- Mock services that intelligently replicate real service behavior
- Test factories for creating agents, tools, and test data
- Custom assertions for domain-specific testing
- Helper functions for common testing patterns
"""

# Import all testing utilities for easy access
from .test_utils import (
    MockLLMService, 
    MockCallTracker, 
    NoOpStreamHandler,
    TestServiceFactory, 
    TestDataBuilders,
    TestAssertions,
    quick_agent_test,
    capability_test
)

# Convenience function for creating calculator tools
def create_calculator_tool():
    """Create a simple calculator tool for testing."""
    # TODO: Implement calculator tool creation
    pass

# Keep backward compatibility with existing imports
# from .test_utils import TestServiceFactory as LegacyTestServiceFactory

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
    # 'LegacyTestServiceFactory'
] 