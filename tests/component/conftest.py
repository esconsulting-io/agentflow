# Component Test Configuration
"""
Configuration for component tests.

Component tests focus on testing individual components in isolation
with minimal external dependencies.
"""

import pytest

from tests.fixtures.session_database import SESSION_TENANT


@pytest.fixture(autouse=True)
def _set_test_tenant():
    """Bind the session tenant for all component tests.

    KnowledgeBase operations require a tenant for DB scoping and S3 bucket naming.
    The tenant is the pytest session's own database (``tests/fixtures/session_database.py``),
    which exists only when ``DATABASE_URL`` locates a PostgreSQL server.
    """
    from framework.context.tool_context import service_principal_context
    from framework.database.connection import get_current_tenant, set_current_tenant
    from framework.knowledge import kb_registry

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
