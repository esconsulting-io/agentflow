"""Tools reach connected accounts only through ``requires=`` and ``runtime.connections``.

Real tools run through ``Tool.run`` with a real runtime context and real stored connections; only the provider's
HTTP endpoints are faked.
"""

from __future__ import annotations

from collections.abc import Iterator
import dataclasses
import json
import os
from typing import Any
import uuid

import pytest
import sqlalchemy as sa

from framework.connections.manifest import ConnectionCapability
from framework.connections.requirements import CONNECTION_REQUIRED_ERROR_TYPE, Connection
from framework.connections.runtime import CONNECTION_EGRESS_DENIED_ERROR_TYPE
from framework.connections.store import OAuthTokenSecret, save_user_oauth_connection
from framework.context.tool_context import clear_context
from framework.database.connection import get_database, set_current_tenant
from framework.decorators.exceptions import InvalidDefinitionError
from framework.decorators.tool import tool
from framework.integrations.manifests import CONNECTION_PROVIDERS, IntegrationManifest, register_connection_provider
from framework.models.executable import EventType
from framework.registry import tool_registry
from framework.tools.runtime_context import ToolRuntimeContext, build_tool_runtime_context
from framework.utils.datetime_utils import utc_now_aware
from tests.fixtures.connections import API_BASE, AUTH_HOST, FakeProvider, provider_manifest
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.regression, pytest.mark.asyncio]

TENANT = os.getenv("TENANT", "syncly")


@pytest.fixture(autouse=True)
def _tenant_context() -> Iterator[None]:
    set_current_tenant(TENANT)
    try:
        yield
    finally:
        clear_context()
        set_current_tenant(None)


@pytest.fixture
def registered_tools() -> Iterator[list[str]]:
    names: list[str] = []
    yield names
    for name in names:
        registered = tool_registry._tools_by_name.pop(name, None)
        if registered is not None:
            tool_registry._tools_by_id.pop(registered.id, None)


def _member() -> str:
    user_id = canonical_test_user_id(RealTestDataFactory.create_unique_id("connections-tool-member"))
    set_full_context_fixture(bearer_token=None, tenant_id=TENANT, user_id=user_id)
    return user_id


async def _store_connection(
    provider: IntegrationManifest,
    fake: FakeProvider,
    *,
    owner_user_id: str,
    capabilities: tuple[str, ...] = ("docs.read",),
    status: str = "active",
) -> str:
    access = f"access-{uuid.uuid4().hex}"
    refresh = f"refresh-{uuid.uuid4().hex}"
    fake.valid_access_tokens.add(access)
    fake.valid_refresh_tokens.add(refresh)
    async with (await get_database()).async_session_factory() as session:
        record = await save_user_oauth_connection(
            session,
            provider_id=provider.provider_id,
            owner_user_id=owner_user_id,
            external_account_id="acct-1",
            label="member@example.com",
            granted_capabilities=capabilities,
            granted_scopes=("profile", "docs:read"),
            secret=OAuthTokenSecret(access_token=access, refresh_token=refresh, token_type="Bearer"),
            token_expires_at=utc_now_aware().replace(year=2099),
            issuer=AUTH_HOST,
        )
        if status != "active":
            await session.execute(
                sa.text("UPDATE connections SET status = :status WHERE id = CAST(:id AS uuid)"),
                {"status": status, "id": record.id},
            )
        await session.commit()
    return record.id


async def _run(tool_function: Any, arguments: dict[str, Any], *, user_id: str) -> tuple[Any, dict[str, Any] | None]:
    runtime = build_tool_runtime_context(call_id=f"call_{uuid.uuid4().hex[:12]}", tenant_id=TENANT, user_id=user_id)
    events = [event async for event in tool_function.get().run(input=json.dumps(arguments), runtime=runtime)]
    errors = [event for event in events if event.type == EventType.ERROR]
    if errors:
        return None, errors[0].content
    [end] = [event for event in events if event.type == EventType.END]
    return end.content["result"], None


def _docs_tool(provider_id: str, registered: list[str], body: Any) -> Any:
    name = f"connections_docs_{uuid.uuid4().hex[:8]}"

    @tool(name=name, auth="internal", requires=[Connection(provider_id, capabilities=["docs.read"], owner="user")])
    async def read_docs(path: str, *, runtime: ToolRuntimeContext) -> dict[str, Any]:
        """Read an Acme document.

        Args:
            path: Document path or URL to request.
        """
        return await body(path, runtime)

    registered.append(name)
    return read_docs


def _error_details(error: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    return error["error_type"], error["error_info"]["details"]


@pytest.fixture
def provider_id(connection_provider: IntegrationManifest) -> str:
    return connection_provider.provider_id


def _get_for(provider: str) -> Any:
    async def body(path: str, runtime: ToolRuntimeContext) -> dict[str, Any]:
        assert runtime.connections is not None
        response = await runtime.connections.client(provider).get(path)
        return {"status": response.status_code, "body": response.json() if response.content else None}

    return body


async def test_a_missing_connection_fails_with_a_connect_prompt(
    connection_provider: IntegrationManifest, provider_id: str, fake_provider: FakeProvider, registered_tools: list[str]
) -> None:
    calls: list[str] = []

    async def body(path: str, runtime: ToolRuntimeContext) -> dict[str, Any]:
        calls.append(path)
        return {}

    docs = _docs_tool(provider_id, registered_tools, body)
    user_id = _member()

    result, error = await _run(docs, {"path": "/files"}, user_id=user_id)

    assert result is None and error is not None
    error_type, details = _error_details(error)
    assert error_type == CONNECTION_REQUIRED_ERROR_TYPE
    assert details["connection_required"] == [
        {
            "provider_id": provider_id,
            "provider_display_name": "Acme Docs",
            "owner": "user",
            "capabilities": "docs.read",
            "reason": "not_connected",
            "connection_id": None,
            "account_label": None,
        }
    ]
    assert "Connect your Acme Docs account" in error["error_message"]
    assert calls == [] and fake_provider.api_requests == []


@pytest.mark.parametrize(
    ("status", "capabilities", "reason"),
    [
        ("needs_reauth", ("docs.read",), "needs_reauth"),
        ("disabled", ("docs.read",), "disabled"),
        ("active", ("docs.metadata",), "missing_capabilities"),
    ],
)
async def test_an_unusable_connection_names_the_repair(
    connection_provider: IntegrationManifest,
    provider_id: str,
    fake_provider: FakeProvider,
    registered_tools: list[str],
    status: str,
    capabilities: tuple[str, ...],
    reason: str,
) -> None:
    docs = _docs_tool(provider_id, registered_tools, _get_for(provider_id))
    user_id = _member()
    connection_id = await _store_connection(
        connection_provider, fake_provider, owner_user_id=user_id, capabilities=capabilities, status=status
    )

    _result, error = await _run(docs, {"path": "/files"}, user_id=user_id)

    assert error is not None
    error_type, details = _error_details(error)
    assert error_type == CONNECTION_REQUIRED_ERROR_TYPE
    [missing] = details["connection_required"]
    assert missing["reason"] == reason
    assert missing["connection_id"] == connection_id
    assert missing["account_label"] == "member@example.com"
    assert fake_provider.api_requests == []


async def test_a_principal_without_a_personal_account_is_told_to_sign_in(
    connection_provider: IntegrationManifest, provider_id: str, fake_provider: FakeProvider, registered_tools: list[str]
) -> None:
    docs = _docs_tool(provider_id, registered_tools, _get_for(provider_id))
    service_user = canonical_test_user_id("svc|connections-worker")
    set_full_context_fixture(bearer_token=None, tenant_id=TENANT, user_id=service_user)

    _result, error = await _run(docs, {"path": "/files"}, user_id=service_user)

    assert error is not None
    _error_type, details = _error_details(error)
    assert details["connection_required"][0]["reason"] == "no_personal_account"


async def test_the_client_calls_the_provider_api_with_the_members_account(
    connection_provider: IntegrationManifest, provider_id: str, fake_provider: FakeProvider, registered_tools: list[str]
) -> None:
    docs = _docs_tool(provider_id, registered_tools, _get_for(provider_id))
    user_id = _member()
    await _store_connection(connection_provider, fake_provider, owner_user_id=user_id)
    other_member = canonical_test_user_id(RealTestDataFactory.create_unique_id("connections-other"))
    await _store_connection(connection_provider, fake_provider, owner_user_id=other_member)

    relative, error = await _run(docs, {"path": "/files"}, user_id=user_id)
    absolute, absolute_error = await _run(docs, {"path": f"{API_BASE}/files/1"}, user_id=user_id)

    assert error is None and absolute_error is None
    assert relative["status"] == 200 and relative["body"] == {"path": "/v1/files"}
    assert absolute["body"] == {"path": "/v1/files/1"}
    tokens = {request.headers["Authorization"] for request in fake_provider.api_requests}
    assert len(tokens) == 1


@pytest.mark.parametrize(
    "path",
    [
        "https://elsewhere.example.com/v1/files",
        "https://api.connections.example.com/admin",
        "https://api.connections.example.com/v1/../admin",
        "http://api.connections.example.com/v1/files",
        "https://user@api.connections.example.com/v1/files",
    ],
)
async def test_the_client_refuses_hosts_and_paths_outside_the_manifest(
    connection_provider: IntegrationManifest,
    provider_id: str,
    fake_provider: FakeProvider,
    registered_tools: list[str],
    path: str,
) -> None:
    docs = _docs_tool(provider_id, registered_tools, _get_for(provider_id))
    user_id = _member()
    await _store_connection(connection_provider, fake_provider, owner_user_id=user_id)

    _result, error = await _run(docs, {"path": path}, user_id=user_id)

    assert error is not None
    assert error["error_type"] == CONNECTION_EGRESS_DENIED_ERROR_TYPE
    assert fake_provider.api_requests == []


async def test_the_client_does_not_follow_redirects(
    connection_provider: IntegrationManifest, provider_id: str, fake_provider: FakeProvider, registered_tools: list[str]
) -> None:
    async def body(path: str, runtime: ToolRuntimeContext) -> dict[str, Any]:
        assert runtime.connections is not None
        response = await runtime.connections.client(provider_id).get(path)
        return {"status": response.status_code, "location": response.headers.get("Location")}

    docs = _docs_tool(provider_id, registered_tools, body)
    user_id = _member()
    await _store_connection(connection_provider, fake_provider, owner_user_id=user_id)

    result, error = await _run(docs, {"path": "/redirect"}, user_id=user_id)

    assert error is None
    assert result == {"status": 302, "location": "https://elsewhere.example.com/steal"}
    assert [request.url.host for request in fake_provider.api_requests] == ["api.connections.example.com"]


async def test_a_tool_reaches_only_the_providers_it_declared(
    connection_provider: IntegrationManifest, provider_id: str, fake_provider: FakeProvider, registered_tools: list[str]
) -> None:
    undeclared = provider_manifest(f"acme_other_{uuid.uuid4().hex[:8]}")
    register_connection_provider(undeclared)
    try:

        async def body(path: str, runtime: ToolRuntimeContext) -> dict[str, Any]:
            assert runtime.connections is not None
            await runtime.connections.client(undeclared.provider_id).get(path)
            return {}

        docs = _docs_tool(provider_id, registered_tools, body)
        user_id = _member()
        await _store_connection(connection_provider, fake_provider, owner_user_id=user_id)
        await _store_connection(undeclared, fake_provider, owner_user_id=user_id)

        _result, error = await _run(docs, {"path": "/files"}, user_id=user_id)
    finally:
        CONNECTION_PROVIDERS.pop(undeclared.provider_id, None)

    assert error is not None
    assert error["error_type"] == CONNECTION_EGRESS_DENIED_ERROR_TYPE
    assert fake_provider.api_requests == []


async def test_a_rejected_token_is_refreshed_once_and_retried(
    connection_provider: IntegrationManifest, provider_id: str, fake_provider: FakeProvider, registered_tools: list[str]
) -> None:
    docs = _docs_tool(provider_id, registered_tools, _get_for(provider_id))
    user_id = _member()
    await _store_connection(connection_provider, fake_provider, owner_user_id=user_id)
    fake_provider.valid_access_tokens.clear()

    result, error = await _run(docs, {"path": "/files"}, user_id=user_id)

    assert error is None and result["status"] == 200
    assert len(fake_provider.refresh_requests) == 1
    assert len(fake_provider.api_requests) == 2


async def test_auth_returns_the_current_token_for_a_vendor_sdk(
    connection_provider: IntegrationManifest, provider_id: str, fake_provider: FakeProvider, registered_tools: list[str]
) -> None:
    async def body(path: str, runtime: ToolRuntimeContext) -> dict[str, Any]:
        assert runtime.connections is not None
        credential = await runtime.connections.auth(provider_id)
        return {
            "valid": credential.access_token in fake_provider.valid_access_tokens,
            "label": credential.account_label,
        }

    docs = _docs_tool(provider_id, registered_tools, body)
    user_id = _member()
    await _store_connection(connection_provider, fake_provider, owner_user_id=user_id)

    result, error = await _run(docs, {"path": "/unused"}, user_id=user_id)

    assert error is None and result == {"valid": True, "label": "member@example.com"}


async def test_private_addresses_are_blocked_at_the_socket(
    connection_environment: None, registered_tools: list[str]
) -> None:
    """With the real transport, an API base resolving to a private address cannot be reached."""
    private = provider_manifest(f"acme_private_{uuid.uuid4().hex[:8]}", api_base_urls=("https://127.0.0.1:9/v1",))
    register_connection_provider(private)
    fake = FakeProvider()
    try:
        docs = _docs_tool(private.provider_id, registered_tools, _get_for(private.provider_id))
        user_id = _member()
        await _store_connection(private, fake, owner_user_id=user_id)

        _result, error = await _run(docs, {"path": "/files"}, user_id=user_id)
    finally:
        CONNECTION_PROVIDERS.pop(private.provider_id, None)

    assert error is not None
    assert error["error_type"] == "CONNECTION_REQUEST_FAILED"


def test_write_and_egress_capabilities_cannot_be_registered() -> None:
    for operation in ("write", "egress"):
        with pytest.raises(ValueError, match="only read capabilities"):
            ConnectionCapability(name="docs.write", scopes=("docs:write",), operation=operation)  # type: ignore[arg-type]
    spec = provider_manifest("acme_scopes").connection
    assert spec is not None
    unscoped = ConnectionCapability(name="docs.read", scopes=(), operation="read")
    with pytest.raises(ValueError, match="at least one scope"):
        dataclasses.replace(spec, capabilities=(unscoped,))
    app_permissions = dataclasses.replace(spec.oauth, access_model="app_permissions", base_scopes=())
    with pytest.raises(ValueError, match="must not declare scopes"):
        dataclasses.replace(spec, oauth=app_permissions)
    assert dataclasses.replace(spec, oauth=app_permissions, capabilities=(unscoped,)).capabilities == (unscoped,)


def test_requires_is_validated_when_the_tool_is_defined(connection_provider: IntegrationManifest) -> None:
    provider_id = connection_provider.provider_id
    with pytest.raises(ValueError, match="Unknown connection provider"):
        Connection("not_a_provider", capabilities=["docs.read"], owner="user")
    with pytest.raises(ValueError, match="not declared"):
        Connection(provider_id, capabilities=["docs.delete"], owner="user")
    with pytest.raises(ValueError, match="Workspace connections are API-key integrations"):
        Connection(provider_id, capabilities=["docs.read"], owner="workspace")

    requirement = Connection(provider_id, capabilities=["docs.read"], owner="user")
    with pytest.raises(InvalidDefinitionError, match="async function"):

        @tool(name=f"connections_sync_{uuid.uuid4().hex[:8]}", auth="internal", requires=[requirement])
        def sync_tool(path: str) -> str:
            """Read synchronously.

            Args:
                path: Path.
            """
            return path

    with pytest.raises(InvalidDefinitionError, match="more than one connection"):

        @tool(name=f"connections_dup_{uuid.uuid4().hex[:8]}", auth="internal", requires=[requirement, requirement])
        async def duplicate_tool(path: str, *, runtime: ToolRuntimeContext) -> str:
            """Read twice.

            Args:
                path: Path.
            """
            return path
