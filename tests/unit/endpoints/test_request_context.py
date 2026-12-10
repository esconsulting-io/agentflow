from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
import pytest

from app import agent_start_service as execution
from app.endpoints import request_context
from app.endpoints.request_context import set_request_tool_context
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.context.tool_context import clear_context, get_auth_principal, get_bearer_token, get_is_tenant_admin
from framework.database import connection
from framework.database.postgresql import PostgreSQLDatabase
from framework.identity.principal import PrincipalRef
from framework.services import settings_service, tenant_config_service
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id


@pytest.fixture(autouse=True)
def reset_tool_context():
    clear_context()
    yield
    clear_context()


def _principal(
    *,
    principal_type: str = "user",
    scopes: list[str] | None = None,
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
        tenant_name="contoso",
        token_scopes=scopes or [],
    )


async def test_request_tool_context_marks_tenant_admin_user():
    await set_request_tool_context(
        current_user=_principal(scopes=["agentflow:admin"]),
        credentials=SimpleNamespace(credentials="token"),
    )

    assert get_is_tenant_admin() is True


async def test_request_tool_context_leaves_machine_principal_unprivileged():
    await set_request_tool_context(
        current_user=_principal(principal_type="machine"),
        credentials=SimpleNamespace(credentials="token"),
    )

    assert get_is_tenant_admin() is False


async def test_request_tool_context_marks_scoped_machine_principal_as_tenant_admin():
    await set_request_tool_context(
        current_user=_principal(principal_type="machine", scopes=["agentflow:admin"]),
        credentials=SimpleNamespace(credentials="token"),
    )

    assert get_is_tenant_admin() is True


async def test_request_tool_context_leaves_non_admin_user_unprivileged():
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
        tenant_name="contoso",
    )
    expected_agent = SimpleNamespace(
        config=SimpleNamespace(available=True), name="MainAgent", role="agent", _db_agent_id="main-agent-id"
    )
    expected_agent.with_runtime_tool_catalog = AsyncMock(return_value=expected_agent)

    async def fake_load_user_settings(user_id: str):
        assert user_id == principal.user_id
        return {"settings": True}

    async def fake_get_agent_by_id(agent_id: str):
        assert agent_id == "main-agent-id"
        assert get_bearer_token() == "request-jwt"
        assert get_auth_principal() is principal
        return expected_agent

    async def fake_resolve_admin(current_user: AuthenticatedPrincipal, *, detail: str):
        assert current_user is principal
        return True

    monkeypatch.setattr(execution, "load_user_settings", fake_load_user_settings)
    monkeypatch.setattr(execution, "get_agent_by_id", fake_get_agent_by_id)
    monkeypatch.setattr(request_context, "is_tenant_admin_principal", fake_resolve_admin)

    timings: dict[str, float] = {}
    user_settings, agent = await execution.init_authenticated_request(
        current_user=principal,
        credentials=HTTPAuthorizationCredentials(scheme="Bearer", credentials="request-jwt"),
        agent_id="main-agent-id",
        timings_ms=timings,
    )

    assert user_settings == {"settings": True}
    assert agent is expected_agent
    assert get_is_tenant_admin() is True
    assert set(timings) == {"auth_user_settings", "auth_agent_load", "auth_admin_resolution"}


@pytest.mark.parametrize("shared_settings", [False, True])
async def test_chat_reuses_settings_checkout_for_verified_profile(
    monkeypatch: pytest.MonkeyPatch, shared_settings: bool
) -> None:
    principal = _principal().model_copy(update={"name": "Verified User"})
    statements: list[str] = []
    checkouts = 0

    async def execute(statement, _params=None):
        statements.append(str(statement))
        return SimpleNamespace(scalar_one_or_none=lambda: None, scalar_one=dict)

    session = SimpleNamespace(execute=execute, commit=AsyncMock())

    @asynccontextmanager
    async def begin():
        # The owned transaction commits when its block exits cleanly.
        yield
        await session.commit()

    session.begin = begin

    @asynccontextmanager
    async def acquire():
        nonlocal checkouts
        checkouts += 1
        yield session

    class Database:
        async_session_factory = staticmethod(acquire)
        get_user_settings = PostgreSQLDatabase.get_user_settings

    get_db = AsyncMock(return_value=Database())
    monkeypatch.setattr(connection, "get_database", get_db)
    monkeypatch.setattr(settings_service, "get_database", get_db)
    monkeypatch.setattr(tenant_config_service, "get_database", get_db)
    monkeypatch.setattr(connection, "get_current_tenant", lambda: principal.tenant_name)
    monkeypatch.setattr(settings_service.extension_registry, "uses_tenant_chat_settings", lambda: shared_settings)
    agent = SimpleNamespace(config=SimpleNamespace(available=True), name="MainAgent")
    agent.with_runtime_tool_catalog = AsyncMock(return_value=agent)
    monkeypatch.setattr(execution, "get_agent_by_id", AsyncMock(return_value=agent))
    monkeypatch.setattr(request_context, "is_tenant_admin_principal", AsyncMock(return_value=False))

    settings, _agent = await execution.init_authenticated_request(
        current_user=principal, credentials=None, agent_id="main-agent-id"
    )

    assert settings == settings_service.DEFAULT_SETTINGS
    expected_statement_fragments = (
        ("FROM tenant_config", "FROM user_settings", "INSERT INTO principal_display_profiles")
        if shared_settings
        else ("FROM user_settings", "INSERT INTO principal_display_profiles")
    )
    assert len(statements) == len(expected_statement_fragments)
    for statement, fragment in zip(statements, expected_statement_fragments, strict=True):
        assert fragment in statement
    session.commit.assert_awaited_once()
    assert checkouts == 1


async def test_chat_initialization_shares_integration_reads_with_preparation_but_not_next_request(
    monkeypatch: pytest.MonkeyPatch,
):
    from framework.integrations import availability

    provider_read = AsyncMock(
        return_value=availability.IntegrationAvailability(
            integration_id="perplexity", configured=True, source="tenant", status="configured"
        )
    )
    availability.clear_integration_availability_resolvers()
    availability.register_integration_availability_resolver("perplexity", provider_read)
    monkeypatch.setattr(execution, "load_user_settings", AsyncMock(return_value={}))
    monkeypatch.setattr(request_context, "is_tenant_admin_principal", AsyncMock(return_value=False))

    async def load_agent(_agent_id: str):
        await availability.get_integration_availability("perplexity", tenant_id="contoso")
        agent = SimpleNamespace(config=SimpleNamespace(available=True), name="MainAgent", _db_agent_id="agent-id")
        agent.with_runtime_tool_catalog = AsyncMock(return_value=agent)
        return agent

    monkeypatch.setattr(execution, "get_agent_by_id", load_agent)
    try:
        for request_number in (1, 2):
            await execution.init_authenticated_request(current_user=_principal(), credentials=None, agent_id="agent-id")
            # Prompt preparation runs in the parent context after gather returns.
            await availability.get_integration_availability("perplexity", tenant_id="contoso")
            assert provider_read.await_count == request_number
    finally:
        availability.clear_integration_availability_resolvers()


async def test_authenticated_request_denies_scoped_off_root_agent(monkeypatch: pytest.MonkeyPatch):
    principal = _principal().model_copy(
        update={
            "runtime_provider": "external",
            "runtime_scope_path": ({"scopeType": "hq", "scopeId": "hq-1"},),
            "runtime_context": {
                "effectiveConfigDetail": {
                    "resourceDecisions": [
                        {
                            "version": "v1",
                            "resource_type": "agent",
                            "resource_id": "agent-1",
                            "strategy": "enablement",
                            "binding_action": "remove",
                            "enabled": False,
                            "scope_type": "hq",
                            "scope_id": "hq-1",
                            "registered": True,
                        }
                    ]
                }
            },
        }
    )
    agent = SimpleNamespace(
        config=SimpleNamespace(available=True), name="MainAgent", role="agent", _db_agent_id="agent-1"
    )

    async def fake_load_user_settings(_user_id: str):
        return {}

    async def fake_get_agent_by_id(_agent_id: str):
        return agent

    async def fake_resolve_admin(_current_user: AuthenticatedPrincipal, *, detail: str):
        return False

    monkeypatch.setattr(execution, "load_user_settings", fake_load_user_settings)
    monkeypatch.setattr(execution, "get_agent_by_id", fake_get_agent_by_id)
    monkeypatch.setattr(request_context, "is_tenant_admin_principal", fake_resolve_admin)

    with pytest.raises(HTTPException) as exc_info:
        await execution.init_authenticated_request(
            current_user=principal,
            credentials=None,
            agent_id="agent-1",
        )

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Agent with ID 'agent-1' not found"
