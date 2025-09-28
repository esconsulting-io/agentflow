# Unit Test Configuration
"""
Configuration for unit tests.

Unit tests focus on testing individual functions and classes in complete isolation.
"""

from unittest.mock import Mock

import pytest

# Apply unit test markers to all tests in this directory
pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.fixture(scope="session")
def unit_test_config():
    """Configuration for unit tests."""
    return {
        "test_timeout": 5,
        "mock_all_external_deps": True,
        "log_level": "CRITICAL",
    }


@pytest.fixture
def mock_llm_service():
    """Mock LLM service for unit tests."""
    mock_service = Mock()
    mock_service.generate_text.return_value = "mock response"
    mock_service.is_available = True
    return mock_service


@pytest.fixture
def mock_agent_registry():
    """Mock agent registry for unit tests."""
    registry = Mock()
    registry.register.return_value = "mock-agent-id"
    registry.get_by_id.return_value = None
    registry.list_all.return_value = []
    return registry
