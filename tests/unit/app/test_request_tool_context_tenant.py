import pytest

from app.endpoints.request_context import set_request_tool_context
from app.middleware.auth0_middleware import Auth0User
from framework.database.connection import get_current_tenant, set_current_tenant

pytestmark = pytest.mark.unit


async def test_set_request_tool_context_binds_database_tenant_context():
    set_current_tenant(None)
    user = Auth0User(
        # ``dev|local-dev-user`` skips the Syncly Core API lookup so this
        # test stays hermetic — the dev-bypass branch in
        # ``require_tenant_admin_principal`` short-circuits to admin.
        auth0_user_id="dev|local-dev-user",
        email="tester@example.com",
        tenant_name="syncly",
    )

    try:
        await set_request_tool_context(current_user=user, credentials=None)
        assert get_current_tenant() == "syncly"
    finally:
        set_current_tenant(None)
