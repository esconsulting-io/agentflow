from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.endpoints.request_context import set_request_tool_context
from app.middleware.auth0_middleware import Auth0User
from framework.context.tool_context import clear_context, get_is_tenant_admin
from framework.services.syncly_user_service import invalidate_permission_cache

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def reset_tool_context():
    clear_context()
    invalidate_permission_cache()
    yield
    clear_context()
    invalidate_permission_cache()


def _principal(
    *,
    principal_type: str = "user",
    scopes: list[str] | None = None,
    raw_token: str | None = "fake-jwt",
) -> Auth0User:
    return Auth0User(
        auth0_user_id="auth0|principal",
        email="principal@example.com",
        tenant_name="syncly",
        principal_type=principal_type,  # type: ignore[arg-type]
        token_scopes=scopes or [],
        raw_token=raw_token,
    )


async def test_request_tool_context_marks_tenant_admin_user():
    """User with ``permissionType=admin`` from the Syncly users table is admin."""
    with patch(
        "app.endpoints.principal_guards.get_user_permission_type",
        new=AsyncMock(return_value="admin"),
    ):
        await set_request_tool_context(
            current_user=_principal(),
            credentials=SimpleNamespace(credentials="token"),
        )

    assert get_is_tenant_admin() is True


async def test_request_tool_context_leaves_machine_principal_unprivileged():
    await set_request_tool_context(
        current_user=_principal(principal_type="machine", raw_token=None),
        credentials=SimpleNamespace(credentials="token"),
    )

    assert get_is_tenant_admin() is False


async def test_request_tool_context_marks_scoped_machine_principal_as_tenant_admin():
    await set_request_tool_context(
        current_user=_principal(principal_type="machine", scopes=["agentflow:admin"], raw_token=None),
        credentials=SimpleNamespace(credentials="token"),
    )

    assert get_is_tenant_admin() is True


async def test_request_tool_context_leaves_non_admin_user_unprivileged():
    """User with ``permissionType=default`` from the Syncly users table is not admin."""
    with patch(
        "app.endpoints.principal_guards.get_user_permission_type",
        new=AsyncMock(return_value="default"),
    ):
        await set_request_tool_context(
            current_user=_principal(),
            credentials=SimpleNamespace(credentials="token"),
        )

    assert get_is_tenant_admin() is False
