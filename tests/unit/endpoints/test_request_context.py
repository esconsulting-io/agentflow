from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi.security import HTTPAuthorizationCredentials
import pytest

from app.endpoints import execution, principal_guards
from app.endpoints.request_context import set_request_tool_context
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.context.tool_context import clear_context, get_auth_principal, get_bearer_token, get_is_tenant_admin
from framework.identity.principal import PrincipalRef
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def reset_tool_context(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(principal_guards.config_settings, "AGENTFLOW_ADMIN_AUTH_PROVIDER", "syncly")
    clear_context()
    yield
    clear_context()


def _principal(
    *,
    principal_type: str = "user",
    scopes: list[str] | None = None,
    raw_token: str | None = "fake-jwt",
) -> AuthenticatedPrincipal:
    identity = PrincipalRef(
        provider="auth0",
        issuer="https://tenant.auth0.test",
        subject=canonical_test_user_id("auth0|principal"),
        kind="service" if principal_type == "machine" else "human",
    )
    return authenticated_principal_fixture(
        identity=identity,
        credential_identity=identity,
        email="principal@example.com",
        tenant_name="syncly",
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


async def test_authenticated_request_binds_context_before_loading_agent(monkeypatch: pytest.MonkeyPatch):
    principal = authenticated_principal_fixture(
        identity=PrincipalRef(
            provider="auth0",
            issuer="https://tenant.auth0.test",
            subject="auth0|principal",
            kind="human",
        ),
        email="principal@example.com",
        tenant_name="syncly",
    )
    expected_agent = object()

    async def fake_load_user_settings(user_id: str):
        assert user_id == principal.user_id
        return {"settings": True}

    async def fake_get_agent_by_id(agent_id: str):
        assert agent_id == "main-agent-id"
        assert get_bearer_token() == "request-jwt"
        assert get_auth_principal() is principal
        return expected_agent

    async def fake_resolve_admin(current_user: AuthenticatedPrincipal):
        assert current_user is principal
        return True

    monkeypatch.setattr(execution, "_load_user_settings", fake_load_user_settings)
    monkeypatch.setattr(execution, "get_agent_by_id", fake_get_agent_by_id)
    monkeypatch.setattr(execution, "_resolve_request_tool_context_admin", fake_resolve_admin)

    user_settings, agent = await execution._init_authenticated_request(
        current_user=principal,
        credentials=HTTPAuthorizationCredentials(scheme="Bearer", credentials="request-jwt"),
        agent_id="main-agent-id",
    )

    assert user_settings == {"settings": True}
    assert agent is expected_agent
    assert get_is_tenant_admin() is True
