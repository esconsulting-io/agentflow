# Unit Test Configuration
"""
Configuration for unit tests.

Unit tests focus on testing individual functions and classes in complete isolation.
"""

from pathlib import Path
import sys

import pytest

from tests.fixtures.fake_llm import fake_tenant_llm, recorded_admission, recorded_metrics  # noqa: F401  # TEST-3 seams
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
    from agentflow_core.agents.agent_factory import AgentFactory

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
    registry = sys.modules.get("agentflow_core.agent_catalog.shared_registry")
    if registry is not None:
        registry.set_agent_registry(None)


def pytest_collection_modifyitems(config, items):  # noqa: ARG001 - pytest hook signature
    """This tier is hermetic: no connection leaves loopback (TEST-4)."""
    restrict_to_loopback(items, Path(__file__).parent)


@pytest.fixture
def cleared_request_context():
    """Start and end the test with an empty request context."""
    from agentflow_core.context.tool_context import clear_context

    clear_context()
    yield
    clear_context()


@pytest.fixture
def isolated_prompt_block_registry():
    """Restore the process-wide prompt block registry after the test."""
    from agentflow_core.prompts.block_registry import prompt_block_registry

    snapshot = prompt_block_registry.snapshot()
    yield
    prompt_block_registry.restore(snapshot)


@pytest.fixture
def mini_model_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    """Enable only ``openai/gpt-5.4-mini`` in every tenant's platform model policy."""
    from tests.fixtures.tenant_model_policy import platform_model_policy, use_tenant_model_policy

    use_tenant_model_policy(monkeypatch, platform_model_policy(enabled={"openai/gpt-5.4-mini"}))


@pytest.fixture
def mini_model_policy_for_tenant_a(monkeypatch: pytest.MonkeyPatch) -> None:
    """Enable only ``openai/gpt-5.4-mini`` and bind ``tenant-a`` as the ambient tenant."""
    from tests.fixtures.tenant_model_policy import platform_model_policy, use_tenant_model_policy

    use_tenant_model_policy(monkeypatch, platform_model_policy(enabled={"openai/gpt-5.4-mini"}), tenant_id="tenant-a")
