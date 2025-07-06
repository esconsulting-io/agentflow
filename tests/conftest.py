"""
Pytest configuration and shared fixtures for the agentflow test suite.

This module provides:
- Test environment setup and teardown
- Shared fixtures for common test objects
- Pytest configuration and markers
- Test utilities and helpers
"""

import pytest
import asyncio
import os
import sys
from pathlib import Path

# Add the framework to Python path for testing
project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

from framework.services import ServiceRegistry
from framework.testing.test_utils import TestServiceFactory


# Pytest configuration
def pytest_configure(config):
    """Configure pytest with custom markers."""
    config.addinivalue_line(
        "markers", 
        "unit: marks tests as unit tests (fast, isolated)"
    )
    config.addinivalue_line(
        "markers", 
        "integration: marks tests as integration tests (medium speed)"
    )
    config.addinivalue_line(
        "markers", 
        "e2e: marks tests as end-to-end tests (slow, requires real services)"
    )
    config.addinivalue_line(
        "markers", 
        "real_services: marks tests that require real API services"
    )


# Event loop fixture for async tests
@pytest.fixture(scope="function")
def event_loop():
    """Create an instance of the default event loop for the test session."""
    loop = asyncio.new_event_loop()
    yield loop
    loop.close()


# Core test fixtures
@pytest.fixture(scope="function")
def clean_registry():
    """Ensure clean service registry for each test."""
    ServiceRegistry.clear()
    yield
    ServiceRegistry.clear()


@pytest.fixture(scope="function") 
def mock_services(clean_registry):
    """Set up mock services for testing."""
    services = TestServiceFactory.setup_test_environment()
    yield services
    ServiceRegistry.clear()


@pytest.fixture(scope="function")
def mock_llm_service():
    """Create a mock LLM service with intelligent responses."""
    return TestServiceFactory.create_mock_llm_service()


@pytest.fixture(scope="function")
def mock_call_tracker():
    """Create a mock call tracker for testing."""
    return TestServiceFactory.create_mock_call_tracker()


@pytest.fixture(scope="function")
def test_agent(mock_services):
    """Create a test agent with mock services."""
    return TestServiceFactory.create_test_agent(
        name="TestAgent",
        enable_planning=False,
        enable_reasoning=False,
        enable_reflection=False,
        enable_retrieval=False
    )


@pytest.fixture(scope="function")
def test_agent_with_tools(mock_services):
    """Create a test agent with tools registered."""
    from tools.basic.calculator import create_calculator_tool
    
    agent = TestServiceFactory.create_test_agent(name="ToolAgent")
    calculator = create_calculator_tool()
    agent.register_tool(calculator)
    
    return agent


# Environment fixtures
@pytest.fixture(scope="session")
def test_env():
    """Test environment configuration."""
    return {
        "OPENAI_API_KEY": os.getenv("OPENAI_API_KEY"),
        "TEST_MODE": "true",
        "LOG_LEVEL": "INFO"
    }


@pytest.fixture(scope="function")
def temp_dir(tmp_path):
    """Provide a temporary directory for test files."""
    return tmp_path


# Skip conditions
def pytest_runtest_setup(item):
    """Skip tests based on markers and environment."""
    if "real_services" in item.keywords:
        if not os.getenv("OPENAI_API_KEY"):
            pytest.skip("Real services tests require OPENAI_API_KEY environment variable")
        if os.getenv("SKIP_REAL_SERVICES", "false").lower() == "true":
            pytest.skip("Real services tests skipped via SKIP_REAL_SERVICES=true")


# Test collection customization
def pytest_collection_modifyitems(config, items):
    """Modify test collection to add markers based on file location."""
    for item in items:
        # Add markers based on test file location
        if "unit" in str(item.fspath):
            item.add_marker(pytest.mark.unit)
        elif "integration" in str(item.fspath):
            item.add_marker(pytest.mark.integration)
        elif "e2e" in str(item.fspath):
            item.add_marker(pytest.mark.e2e)
        
        # Mark async tests
        if asyncio.iscoroutinefunction(item.function):
            item.add_marker(pytest.mark.asyncio) 