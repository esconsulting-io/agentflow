"""A cached/database tenant must never outrank a different bound execution identity."""

from unittest.mock import AsyncMock

import pytest

from config.settings import settings
from framework.context import tool_context
from framework.database import connection
from framework.registry import GlobalToolRegistry
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def isolated_context():
    database = connection.set_current_tenant(None)
    execution = tool_context.current_tenant_id.set(None)
    principal = tool_context.current_auth_principal.set(None)
    try:
        yield
    finally:
        tool_context.current_auth_principal.reset(principal)
        tool_context.current_tenant_id.reset(execution)
        connection._current_tenant.reset(database)


@pytest.mark.parametrize("identity_source", ["execution", "principal"])
async def test_bound_identity_mismatch_refuses_database_and_cache_before_io(monkeypatch, identity_source):
    monkeypatch.setenv("TENANT", "tenant_a")
    connect = AsyncMock(side_effect=AssertionError("A mismatched business tenant reached database admission"))
    monkeypatch.setattr(connection._tenant_database_registry, "get_or_create", connect)
    if identity_source == "execution":
        tool_context.set_tenant_context("tenant_b")
    else:
        tool_context.set_auth_principal(
            authenticated_principal_fixture(user_id="signed-caller", tenant_name="tenant_b")
        )
    tools = GlobalToolRegistry()
    with pytest.raises(RuntimeError, match="does not match the bound execution identity"):
        await connection.get_database()
    with pytest.raises(RuntimeError, match="does not match the bound execution identity"):
        await tools.get_tenant_state()
    assert tools._tenant_states == {}
    connect.assert_not_awaited()


async def test_standalone_and_explicit_service_worker_identity_keep_their_authorized_tenant(monkeypatch):
    monkeypatch.setattr(settings, "AGENTFLOW_TENANT_ROUTING_MODE", "configured")
    monkeypatch.setenv("TENANT", "standalone_tenant")
    sentinel = object()
    connect = AsyncMock(return_value=sentinel)
    monkeypatch.setattr(connection._tenant_database_registry, "get_or_create", connect)
    assert await connection.get_database() is sentinel
    assert connect.await_args.args == ("standalone_tenant",)
    async with connection.tenant_context("worker_tenant"):
        with tool_context.service_principal_context("worker_tenant"):
            assert await connection.get_database() is sentinel
            assert connect.await_args.args == ("worker_tenant",)
    assert connection.require_resolved_tenant_name() == "standalone_tenant"


async def test_context_only_mode_refuses_ambient_tenant_but_accepts_explicit_worker_lifecycle(monkeypatch):
    monkeypatch.setenv("TENANT", "ambient_tenant")
    monkeypatch.setattr(settings, "AGENTFLOW_TENANT_ROUTING_MODE", "context")
    connect = AsyncMock(return_value=object())
    monkeypatch.setattr(connection._tenant_database_registry, "get_or_create", connect)
    tools = GlobalToolRegistry()
    for read in (connection.get_database, tools.get_tenant_state):
        with pytest.raises(RuntimeError, match="Tenant is required"):
            await read()
    assert tools._tenant_states == {}
    connect.assert_not_awaited()
    async with connection.tenant_context("worker_tenant"):
        with tool_context.service_principal_context("worker_tenant"):
            assert await connection.get_database() is connect.return_value
            assert connection.require_resolved_tenant_name() == "worker_tenant"
    assert connect.await_args.args == ("worker_tenant",)
    assert connection.resolved_tenant_name() is None
    with pytest.raises(RuntimeError, match="Tenant is required"):
        await connection.get_database()
    assert connect.await_count == 1


@pytest.mark.parametrize("identity_source", ["execution", "principal", "database"])
async def test_warm_provider_credentials_require_matching_bound_identity(monkeypatch, identity_source):
    """Warm and cold paths must enforce the same tenant, without a DB read on a valid hit."""
    from contextlib import asynccontextmanager

    from framework.connections import workspace_keys
    from framework.services import tenant_llm_service as llm

    monkeypatch.setenv("TENANT", "configured_tenant")
    monkeypatch.setattr(settings, "AGENTFLOW_TENANT_ROUTING_MODE", "configured")
    llm_service = llm.TenantLLMService()
    llm_service._fetch_and_decrypt_tenant_key = AsyncMock(return_value="synthetic-llm-key")

    class _Database:
        @asynccontextmanager
        async def async_session_factory(self):
            yield None

    monkeypatch.setattr(workspace_keys, "get_database", AsyncMock(return_value=_Database()))
    monkeypatch.setattr(
        workspace_keys,
        "resolve_workspace_api_key",
        AsyncMock(
            return_value=workspace_keys.WorkspaceApiKey(
                provider_id="perplexity",
                connection_id="00000000-0000-4000-8000-000000000001",
                source="tenant",
                fields={"api_key": "synthetic-external-key"},
            )
        ),
    )

    async def external_key(tenant: str) -> str:
        key = await workspace_keys.resolve_tenant_workspace_api_key(tenant, provider_id="perplexity")
        return key.value("api_key")

    previous = llm._credential_cache.copy()
    try:
        # An explicit unbound standalone caller remains supported despite configured fallback.
        assert await llm_service._get_tenant_key("tenant_a", "openai") == "synthetic-llm-key"
        assert await external_key("tenant_a") == "synthetic-external-key"
        credentials = llm.ResolvedLiteLLMCredentials({"api_key": "synthetic-llm-key"})
        llm.store_tenant_litellm_credentials("tenant_a", "openai/gpt-5.4", credentials)

        if identity_source == "execution":
            tool_context.set_tenant_context("tenant_b")
        elif identity_source == "principal":
            tool_context.set_auth_principal(
                authenticated_principal_fixture(user_id="signed-caller", tenant_name="tenant_b")
            )
        else:
            connection.set_current_tenant("tenant_b")
        with pytest.raises(RuntimeError, match="does not match the bound execution identity"):
            await external_key("tenant_a")
        with pytest.raises(RuntimeError, match="does not match the bound execution identity"):
            await llm_service._get_tenant_key("tenant_a", "openai")
        with pytest.raises(RuntimeError, match="does not match the bound execution identity"):
            llm.cached_tenant_litellm_credentials("tenant_a", "openai/gpt-5.4")
        with pytest.raises(RuntimeError, match="does not match the bound execution identity"):
            llm.store_tenant_litellm_credentials("tenant_a", "openai/gpt-5.4", credentials)

        tool_context.current_tenant_id.set(None)
        tool_context.current_auth_principal.set(None)
        connection.set_current_tenant(None)
        with monkeypatch.context() as context_mode:
            context_mode.setattr(settings, "AGENTFLOW_TENANT_ROUTING_MODE", "context")
            with pytest.raises(RuntimeError, match="Tenant is required"):
                await external_key("tenant_a")
            with pytest.raises(RuntimeError, match="Tenant is required"):
                llm.cached_tenant_litellm_credentials("tenant_a", "openai/gpt-5.4")
        async with connection.tenant_context("tenant_a"):
            with tool_context.service_principal_context("tenant_a"):
                assert await external_key("tenant_a") == "synthetic-external-key"
                assert await llm_service._get_tenant_key("tenant_a", "openai") == "synthetic-llm-key"
                assert llm.cached_tenant_litellm_credentials("tenant_a", "openai/gpt-5.4") == credentials
        assert connection.get_current_tenant() is None
        assert llm_service._fetch_and_decrypt_tenant_key.await_count == 1
        # Workspace keys are read per call; a mismatched identity never reaches the read.
        assert workspace_keys.resolve_workspace_api_key.await_count == 2
    finally:
        llm._credential_cache.clear()
        llm._credential_cache.update(previous)


@pytest.mark.parametrize("identity_source", ["execution", "principal"])
async def test_warm_tenant_settings_cannot_bypass_execution_identity(monkeypatch, identity_source):
    from framework.services import tenant_config_service

    tenant = "cache_boundary_a"
    connection.set_current_tenant(tenant)
    tenant_config_service._service_tier_cache.set(tenant, "priority")
    connect = AsyncMock(side_effect=AssertionError("A warm configuration read reached the database"))
    monkeypatch.setattr(tenant_config_service, "get_database", connect)
    try:
        assert await tenant_config_service.get_tenant_service_tier() == "priority"
        if identity_source == "execution":
            tool_context.set_tenant_context("cache_boundary_b")
        else:
            tool_context.set_auth_principal(
                authenticated_principal_fixture(user_id="signed-caller", tenant_name="cache_boundary_b")
            )
        with pytest.raises(RuntimeError, match="does not match the bound execution identity"):
            await tenant_config_service.get_tenant_service_tier()
        connect.assert_not_awaited()
    finally:
        tenant_config_service._service_tier_cache.delete(tenant)
