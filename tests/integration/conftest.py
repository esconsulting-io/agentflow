# Integration Test Configuration
"""
Configuration for integration tests.

Integration tests focus on testing interactions between multiple components
and systems.
"""

import pytest


@pytest.fixture(scope="session")
def integration_test_config():
    """Configuration for integration tests."""
    return {
        "test_timeout": 60,
        "allow_external_services": True,
        "log_level": "DEBUG",
    }
