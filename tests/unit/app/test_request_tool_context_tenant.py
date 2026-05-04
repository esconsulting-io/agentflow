import pytest

from app.endpoints.request_context import set_request_tool_context
from app.middleware.auth0_middleware import Auth0User
from framework.database.connection import get_current_tenant, set_current_tenant

pytestmark = pytest.mark.unit


def test_set_request_tool_context_binds_database_tenant_context():
    set_current_tenant(None)
    user = Auth0User(
        auth0_user_id="auth0|tester",
        email="tester@example.com",
        tenant_name="syncly",
    )

    try:
        set_request_tool_context(current_user=user, credentials=None)
        assert get_current_tenant() == "syncly"
    finally:
        set_current_tenant(None)
