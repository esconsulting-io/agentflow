from types import SimpleNamespace

import pytest

from app.endpoints.request_context import set_request_tool_context
from app.middleware.auth0_middleware import Auth0User
from framework.context.tool_context import clear_context, get_is_tenant_admin

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def reset_tool_context():
    clear_context()
    yield
    clear_context()


def _principal(
    *,
    principal_type: str = "user",
    scopes: list[str] | None = None,
) -> Auth0User:
    return Auth0User(
        auth0_user_id="auth0|principal",
        email="principal@example.com",
        tenant_name="syncly",
        principal_type=principal_type,  # type: ignore[arg-type]
        token_scopes=scopes or [],
    )


def test_request_tool_context_marks_tenant_admin_user():
    set_request_tool_context(
        current_user=_principal(scopes=["tenant:admin"]),
        credentials=SimpleNamespace(credentials="token"),
    )

    assert get_is_tenant_admin() is True


def test_request_tool_context_leaves_machine_principal_unprivileged():
    set_request_tool_context(
        current_user=_principal(principal_type="machine"),
        credentials=SimpleNamespace(credentials="token"),
    )

    assert get_is_tenant_admin() is False


def test_request_tool_context_marks_scoped_machine_principal_as_tenant_admin():
    set_request_tool_context(
        current_user=_principal(principal_type="machine", scopes=["agentflow:admin"]),
        credentials=SimpleNamespace(credentials="token"),
    )

    assert get_is_tenant_admin() is True


def test_request_tool_context_leaves_non_admin_user_unprivileged():
    set_request_tool_context(
        current_user=_principal(),
        credentials=SimpleNamespace(credentials="token"),
    )

    assert get_is_tenant_admin() is False
