# Component Test Configuration
"""
Configuration for component tests.

Component tests focus on testing individual components in isolation
with minimal external dependencies.
"""

from pathlib import Path

import pytest

from tests.fixtures.hermetic import restrict_to_loopback
from tests.fixtures.session_database import SESSION_TENANT


@pytest.fixture(autouse=True)
def _set_test_tenant():
    """Bind the session tenant for all component tests.

    KnowledgeBase operations require a tenant for DB scoping and S3 bucket naming.
    The tenant is the pytest session's own database (``tests/fixtures/session_database.py``),
    which exists only when ``DATABASE_URL`` locates a PostgreSQL server.
    """
    from agentflow_core.context.tool_context import service_principal_context
    from agentflow_core.database.connection import get_current_tenant, set_current_tenant
    from agentflow_core.knowledge import kb_registry

    previous = get_current_tenant()
    set_current_tenant(SESSION_TENANT)
    try:
        yield
    finally:
        # A test may clear its context; cleanup still belongs to this owned tenant.
        set_current_tenant(SESSION_TENANT)
        try:
            with service_principal_context(SESSION_TENANT):
                kb_registry.clear()
        finally:
            set_current_tenant(previous)


@pytest.fixture
def gpt_5_4_model_policy_for_tenant_a(monkeypatch: pytest.MonkeyPatch) -> None:
    """Enable ``openai/gpt-5.4`` and ``openai/gpt-5.4-mini`` and bind ``tenant-a`` as the ambient tenant."""
    from tests.fixtures.tenant_model_policy import platform_model_policy, use_tenant_model_policy

    use_tenant_model_policy(
        monkeypatch, platform_model_policy(enabled={"openai/gpt-5.4", "openai/gpt-5.4-mini"}), tenant_id="tenant-a"
    )


def pytest_collection_modifyitems(config, items):  # noqa: ARG001 - pytest hook signature
    """This tier is hermetic: no connection leaves loopback (TEST-4)."""
    restrict_to_loopback(items, Path(__file__).parent)
