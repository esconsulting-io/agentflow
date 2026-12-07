# Unit Test Configuration
"""
Configuration for unit tests.

Unit tests focus on testing individual functions and classes in complete isolation.
"""

from pathlib import Path
import sys

import pytest

from tests.fixtures.hermetic import restrict_to_loopback


@pytest.fixture(scope="session", autouse=True)
def _complete_lazy_prompt_block_registration() -> None:
    """Finish the registry's lazy agent discovery before any test snapshots it.

    ``prompt_block_registry.list()`` lazily calls
    ``AgentFactory.ensure_implementations_registered()``, whose agent-module
    imports register the built-in ``*_role`` static blocks exactly once per
    process. Tests isolate the registry by snapshotting and restoring
    ``prompt_block_registry._blocks``; if that first lazy import happened inside
    such a window, the restore dropped the role blocks permanently because the
    agent modules are already cached in ``sys.modules`` and never re-register.
    Running discovery once up front makes every snapshot include them.
    """
    from framework.agents.agent_factory import AgentFactory

    AgentFactory.ensure_implementations_registered()


@pytest.fixture(autouse=True)
def _reset_agent_registry():
    """Reset agent registry between unit tests to prevent cross-test pollution.

    Some unit tests import framework.agents modules which trigger agent registration
    as a side effect. This corrupts the global registry for subsequent tests that
    expect it to be uninitialized (e.g., test_prompt_endpoints which patches get_agent_by_id).
    Resetting to None ensures each test starts with a clean slate.
    """
    yield
    registry = sys.modules.get("framework.agents.shared_registry")
    if registry is not None:
        registry.set_agent_registry(None)


def pytest_collection_modifyitems(config, items):  # noqa: ARG001 - pytest hook signature
    """This tier is hermetic: no connection leaves loopback (TEST-4)."""
    restrict_to_loopback(items, Path(__file__).parent)
