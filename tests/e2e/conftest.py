# End-to-End Test Configuration
"""
Configuration for end-to-end tests.

E2E tests focus on testing complete user workflows and system scenarios
from start to finish.
"""

import pytest


@pytest.fixture(scope="session")
def e2e_test_config():
    """Configuration for end-to-end tests."""
    return {
        "test_timeout": 120,
        "use_real_services": True,
        "cleanup_after_test": True,
        "log_level": "INFO",
    }
