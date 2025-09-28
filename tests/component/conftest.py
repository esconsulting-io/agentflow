# Component Test Configuration
"""
Configuration for component tests.

Component tests focus on testing individual components in isolation
with minimal external dependencies.
"""

import pytest

# Apply component test markers to all tests in this directory
pytestmark = [pytest.mark.component, pytest.mark.medium]


@pytest.fixture(scope="session")
def component_test_config():
    """Configuration for component tests."""
    return {
        "test_timeout": 30,
        "mock_external_services": True,
        "log_level": "INFO",
    }


@pytest.fixture
def component_agent():
    """Create a basic agent for component testing."""
    from framework.agents.agent import Agent

    return Agent(
        name="TestComponentAgent",
        description="Agent for component testing",
        enable_retrieval=False,
        enable_planning=False,
    )


@pytest.fixture
def component_knowledge_base():
    """Create a basic knowledge base for component testing."""
    from framework.knowledge.knowledge_base import KnowledgeBase

    return KnowledgeBase(name="TestComponentKB", description="KB for component testing", source_paths=[])
