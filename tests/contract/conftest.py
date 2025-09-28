# Contract Test Configuration
"""
Configuration for contract tests.

Contract tests focus on testing API contracts, schemas, and interfaces
to ensure backwards compatibility.
"""

import pytest


@pytest.fixture(scope="session")
def contract_test_config():
    """Configuration for contract tests."""
    return {
        "test_timeout": 10,
        "strict_schema_validation": True,
        "log_level": "WARNING",
    }
