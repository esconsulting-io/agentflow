# Unit Test Configuration
"""
Configuration for unit tests.

Unit tests focus on testing individual functions and classes in complete isolation.
"""

import pytest

# Apply unit test markers to all tests in this directory
pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.fixture(autouse=True)
def _reset_agent_registry():
    """Reset agent registry between unit tests to prevent cross-test pollution.

    Some unit tests import framework.agents modules which trigger agent registration
    as a side effect. This corrupts the global registry for subsequent tests that
    expect it to be uninitialized (e.g., test_prompt_endpoints which patches get_agent_by_id).
    Resetting to None ensures each test starts with a clean slate.
    """
    yield
    try:
        from framework.agents.shared_registry import set_agent_registry

        set_agent_registry(None)
    except ImportError:
        pass
