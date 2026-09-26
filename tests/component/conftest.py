# Component Test Configuration
"""
Configuration for component tests.

Component tests focus on testing individual components in isolation
with minimal external dependencies.
"""

import pytest

from tests.fixtures.session_database import SESSION_TENANT

# Apply component test markers to all tests in this directory
pytestmark = [pytest.mark.component, pytest.mark.medium]


@pytest.fixture(autouse=True)
def _set_test_tenant():
    """Bind the session tenant for all component tests.

    KnowledgeBase operations require a tenant for DB scoping and S3 bucket naming.
    The tenant is the pytest session's own database (``tests/fixtures/session_database.py``),
    which exists only when ``DATABASE_URL`` locates a PostgreSQL server.
    """
    from framework.database.connection import set_current_tenant

    set_current_tenant(SESSION_TENANT)
    yield
    set_current_tenant(None)

    # Clear KB registry to prevent state leaking between tests
    from framework.knowledge import kb_registry

    kb_registry.clear()
