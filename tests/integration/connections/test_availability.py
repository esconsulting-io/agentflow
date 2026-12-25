"""A member learns which provider accounts an agent's tools need, and a missing one reaches chat as a connect card.

Real tools, real stored connections and the real public event projection run against PostgreSQL; only the
provider's HTTP endpoints are faked.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
import dataclasses
import json
from typing import Any
import uuid

from fastapi import FastAPI
import httpx
import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy import event

from agentflow_core.agent_chat_error_classifier import TOOL_FAILURE_USER_MESSAGE
from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.endpoints import connections as connections_endpoints, shared as shared_endpoint
from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry
from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.bundled.agents.eval_improver_agent import EVAL_IMPROVER_AGENT_ID, EvalImproverAgent
from agentflow_core.connections.availability import agent_connection_availability
from agentflow_core.connections.requirements import CONNECTION_REQUIRED_ERROR_TYPE, Connection
from agentflow_core.connections.store import OAuthTokenSecret, save_user_oauth_connection
from agentflow_core.database.connection import get_database
from agentflow_core.decorators.tool import tool
from agentflow_core.integrations.manifests import register_connection_provider
from agentflow_core.models.executable import Event, EventType
from agentflow_core.provider_catalog.integrations import CONNECTION_PROVIDERS, IntegrationManifest
from agentflow_core.streaming.event_json import event_to_public_dict
from agentflow_core.tools.registry import tool_registry
from agentflow_core.tools.runtime_context import ToolRuntimeContext, build_tool_runtime_context
from agentflow_core.tools.tool import Tool
from agentflow_core.utils.datetime_utils import utc_now_aware
from tests.fixtures.admin_only_agent import declare_admin_only
from tests.fixtures.connections import AUTH_HOST, provider_manifest
from tests.fixtures.prerequisites import session_tenant
from tests.fixtures.principals import (
    authenticated_principal_fixture,
    canonical_test_user_id,
    set_full_context_fixture,
)
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.regression,
    pytest.mark.asyncio,
    pytest.mark.usefixtures("bound_connection_tenant"),
]


@pytest.fixture
def providers(connection_environment: None) -> Iterator[list[IntegrationManifest]]:
    del connection_environment
    manifests = [provider_manifest(f"acme_docs_{uuid.uuid4().hex[:8]}") for _ in range(3)]
    for manifest in manifests:
        register_connection_provider(manifest)
    try:
        yield manifests
    finally:
        for manifest in manifests:
            CONNECTION_PROVIDERS.pop(manifest.provider_id, None)


@pytest.fixture
def make_tool() -> Iterator[Any]:
    names: list[str] = []

    def build(*requirements: Connection) -> Tool:
        name = f"connections_availability_{uuid.uuid4().hex[:8]}"

        @tool(name=name, auth="internal", requires=list(requirements))
        async def read_docs(path: str, *, runtime: ToolRuntimeContext) -> dict[str, Any]:
            """Read an Acme document.

            Args:
                path: Document path to request.
            """
            assert runtime.connections is not None
            return {"path": path}

        names.append(name)
        return read_docs.get()

    yield build
    for name in names:
        registered = tool_registry._tools_by_name.pop(name, None)
        if registered is not None:
            tool_registry._tools_by_id.pop(registered.id, None)


def _member() -> str:
    return canonical_test_user_id(RealTestDataFactory.create_unique_id("connections-availability-member"))


async def _connect(provider: IntegrationManifest, *, owner_user_id: str, capabilities: tuple[str, ...]) -> str:
    async with (await get_database()).async_session_factory() as session:
        record = await save_user_oauth_connection(
            session,
            provider_id=provider.provider_id,
            owner_user_id=owner_user_id,
            external_account_id=f"acct-{uuid.uuid4().hex[:6]}",
            label="member@example.com",
            granted_capabilities=capabilities,
            granted_scopes=("profile", "docs:read", "docs:meta"),
            secret=OAuthTokenSecret(access_token="access", refresh_token="refresh", token_type="Bearer"),
            token_expires_at=utc_now_aware().replace(year=2099),
            issuer=AUTH_HOST,
        )
        await session.commit()
    return record.id


async def _set_status(connection_id: str, status: str) -> None:
    async with (await get_database()).async_session_factory() as session:
        await session.execute(
            sa.text("UPDATE connections SET status = :status WHERE id = CAST(:id AS uuid)"),
            {"status": status, "id": connection_id},
        )
        await session.commit()


async def _availability_with_query_count(owner_user_id: str, tools: list[Tool]) -> tuple[list[Any], int]:
    database = await get_database()
    statements: list[str] = []

    def count(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        statements.append(statement)

    async with database.async_session_factory() as session:
        event.listen(database.engine.sync_engine, "before_cursor_execute", count)
        try:
            result = await agent_connection_availability(session, owner_user_id=owner_user_id, tools=tools)
        finally:
            event.remove(database.engine.sync_engine, "before_cursor_execute", count)
    return result, len(statements)


async def test_availability_merges_requirements_per_provider_and_names_each_reason(
    providers: list[IntegrationManifest], make_tool: Any
) -> None:
    drive, wiki, tracker = providers
    member = _member()
    read_only = make_tool(Connection(drive.provider_id, capabilities=["docs.read"], owner="user"))
    metadata = make_tool(
        Connection(drive.provider_id, capabilities=["docs.metadata"], owner="user"),
        Connection(wiki.provider_id, capabilities=["docs.read"], owner="user"),
    )
    tracker_tool = make_tool(Connection(tracker.provider_id, capabilities=["docs.read"], owner="user"))
    drive_connection = await _connect(drive, owner_user_id=member, capabilities=("docs.read",))
    tracker_connection = await _connect(tracker, owner_user_id=member, capabilities=("docs.read",))
    await _set_status(tracker_connection, "needs_reauth")

    availability, _ = await _availability_with_query_count(member, [read_only, metadata, tracker_tool])

    by_provider = {item.provider_id: item for item in availability}
    assert [item.provider_id for item in availability] == sorted(by_provider)
    assert by_provider[drive.provider_id].capabilities == ("docs.read", "docs.metadata")
    assert by_provider[drive.provider_id].tool_names == tuple(sorted([read_only.name, metadata.name]))
    assert by_provider[drive.provider_id].reason == "missing_capabilities"
    assert by_provider[drive.provider_id].connection_id == drive_connection
    assert by_provider[drive.provider_id].account_label == "member@example.com"
    assert by_provider[wiki.provider_id].reason == "not_connected"
    assert by_provider[wiki.provider_id].connection_id is None
    assert by_provider[tracker.provider_id].reason == "needs_reauth"
    assert by_provider[tracker.provider_id].connection_id == tracker_connection

    async with (await get_database()).async_session_factory() as session:
        await session.execute(
            sa.text("UPDATE connections SET granted_capabilities = CAST(:caps AS jsonb) WHERE id = CAST(:id AS uuid)"),
            {"caps": json.dumps(["docs.read", "docs.metadata"]), "id": drive_connection},
        )
        await session.commit()
    refreshed, _ = await _availability_with_query_count(member, [read_only, metadata])
    assert {item.provider_id: item.available for item in refreshed} == {
        drive.provider_id: True,
        wiki.provider_id: False,
    }
    assert all(item.reason is None for item in refreshed if item.available)

    other_member, _ = await _availability_with_query_count(_member(), [read_only])
    assert [(item.reason, item.connection_id) for item in other_member] == [("not_connected", None)]


async def test_availability_reads_connections_once_however_many_tools_and_providers(
    providers: list[IntegrationManifest], make_tool: Any
) -> None:
    member = _member()
    for provider in providers:
        await _connect(provider, owner_user_id=member, capabilities=("docs.read",))
    one_tool = [make_tool(Connection(providers[0].provider_id, capabilities=["docs.read"], owner="user"))]
    many_tools = [
        make_tool(Connection(provider.provider_id, capabilities=[capability], owner="user"))
        for provider in providers
        for capability in ("docs.read", "docs.metadata")
        for _ in range(4)
    ]

    small, small_queries = await _availability_with_query_count(member, one_tool)
    large, large_queries = await _availability_with_query_count(member, many_tools)
    none, no_queries = await _availability_with_query_count(member, [])

    assert len(small) == 1 and len(large) == len(providers)
    assert small_queries == large_queries == 1
    assert none == [] and no_queries == 0


async def test_availability_reports_a_provider_the_deployment_no_longer_offers(
    providers: list[IntegrationManifest], make_tool: Any
) -> None:
    drive, wiki, _ = providers
    member = _member()
    await _connect(drive, owner_user_id=member, capabilities=("docs.read",))
    drive_tool = make_tool(Connection(drive.provider_id, capabilities=["docs.read"], owner="user"))
    wiki_tool = make_tool(Connection(wiki.provider_id, capabilities=["docs.read"], owner="user"))
    CONNECTION_PROVIDERS.pop(drive.provider_id)

    mixed, mixed_queries = await _availability_with_query_count(member, [drive_tool, wiki_tool])
    only_disabled, disabled_queries = await _availability_with_query_count(member, [drive_tool])

    by_provider = {item.provider_id: item for item in mixed}
    assert by_provider[drive.provider_id].reason == "provider_disabled"
    assert by_provider[drive.provider_id].provider_display_name == drive.provider_id
    assert by_provider[drive.provider_id].connection_id is None
    assert by_provider[wiki.provider_id].reason == "not_connected"
    assert mixed_queries == 1
    assert [item.reason for item in only_disabled] == ["provider_disabled"]
    assert disabled_queries == 0


@pytest_asyncio.fixture
async def member_client(make_tool: Any, providers: list[IntegrationManifest]) -> AsyncIterator[tuple[Any, ...]]:
    principal = authenticated_principal_fixture(
        user_id=RealTestDataFactory.create_unique_id("connections-availability-api"), tenant_name=session_tenant()
    )
    agent_tools = connections_endpoints.AgentTools(
        agent_id="agent-under-test",
        tools=(make_tool(Connection(providers[0].provider_id, capabilities=["docs.read"], owner="user")),),
    )
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(connections_endpoints.router, prefix="/api/v1")
    app.dependency_overrides[connections_endpoints.get_current_user] = lambda: principal
    app.dependency_overrides[connections_endpoints.accessible_agent_tools] = lambda: agent_tools
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver/api/v1") as client:
        yield client, principal, agent_tools


async def test_availability_endpoint_returns_the_exact_contract(
    member_client: tuple[Any, ...], providers: list[IntegrationManifest]
) -> None:
    client, principal, agent_tools = member_client
    [tool_under_test] = agent_tools.tools

    missing = await client.get("/connections/availability", params={"agent_id": "agent-under-test"})
    assert missing.status_code == 200
    assert missing.json() == {
        "agent_id": "agent-under-test",
        "requirements": [
            {
                "provider_id": providers[0].provider_id,
                "provider_display_name": "Acme Docs",
                "owner": "user",
                "capabilities": ["docs.read"],
                "tool_names": [tool_under_test.name],
                "available": False,
                "reason": "not_connected",
                "connection_id": None,
                "account_label": None,
            }
        ],
    }

    connection_id = await _connect(providers[0], owner_user_id=principal.user_id, capabilities=("docs.read",))
    connected = (await client.get("/connections/availability", params={"agent_id": "agent-under-test"})).json()
    [requirement] = connected["requirements"]
    assert (requirement["available"], requirement["reason"], requirement["connection_id"]) == (
        True,
        None,
        connection_id,
    )


ADMIN_ONLY_AGENT_ID = EVAL_IMPROVER_AGENT_ID


@pytest_asyncio.fixture
async def registry_client(bootstrapped_tenant: str) -> AsyncIterator[Any]:
    """The availability endpoint over the tenant's real agent registry, for a member or a tenant admin."""
    await bootstrap_tenant(await get_database())
    try:
        previous = shared_endpoint.get_agent_registry()
    except RuntimeError:
        previous = None
    shared_endpoint.set_agent_registry(DatabaseBackedRegistry())
    opened: list[httpx.AsyncClient] = []

    def client_for(*, token_scopes: tuple[str, ...] = ()) -> httpx.AsyncClient:
        principal = authenticated_principal_fixture(
            user_id=RealTestDataFactory.create_unique_id("connections-availability-access"),
            tenant_name=bootstrapped_tenant,
            token_scopes=token_scopes,
        )
        app = FastAPI()
        app.add_exception_handler(ApiError, api_error_handler)
        app.include_router(connections_endpoints.router, prefix="/api/v1")
        app.dependency_overrides[connections_endpoints.get_current_user] = lambda: principal
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver/api/v1")
        opened.append(client)
        return client

    try:
        yield client_for
    finally:
        for client in opened:
            await client.aclose()
        shared_endpoint.set_agent_registry(previous)


async def test_availability_refuses_an_agent_the_member_cannot_use_and_an_unknown_agent(
    registry_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    declare_admin_only(monkeypatch, EvalImproverAgent)
    member = registry_client()
    admin = registry_client(token_scopes=("agentflow:admin",))

    refused = await member.get("/connections/availability", params={"agent_id": ADMIN_ONLY_AGENT_ID})
    unknown = await member.get("/connections/availability", params={"agent_id": str(uuid.uuid4())})
    allowed = await admin.get("/connections/availability", params={"agent_id": ADMIN_ONLY_AGENT_ID})

    assert refused.status_code == 403, refused.text
    assert refused.json()["code"] == "agent_use_denied"
    assert unknown.status_code == 404, unknown.text
    assert unknown.json()["code"] == "agent_not_found"
    for response in (refused, unknown):
        assert "requirements" not in response.text and "tool_names" not in response.text
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["agent_id"] == ADMIN_ONLY_AGENT_ID


async def _connection_required_event(tool_under_test: Tool, *, user_id: str) -> Event:
    set_full_context_fixture(bearer_token=None, tenant_id=session_tenant(), user_id=user_id)
    runtime = build_tool_runtime_context(
        call_id=f"call_{uuid.uuid4().hex[:12]}", tenant_id=session_tenant(), user_id=user_id
    )
    events = [event async for event in tool_under_test.run(input=json.dumps({"path": "/doc"}), runtime=runtime)]
    [error] = [item for item in events if item.type == EventType.ERROR]
    return error


async def test_missing_connections_preserve_typed_auth_diagnostics(
    providers: list[IntegrationManifest], make_tool: Any
) -> None:
    drive, wiki, _ = providers
    member = _member()
    tool_under_test = make_tool(
        Connection(drive.provider_id, capabilities=["docs.read"], owner="user"),
        Connection(wiki.provider_id, capabilities=["docs.read", "docs.metadata"], owner="user"),
    )
    wiki_connection = await _connect(wiki, owner_user_id=member, capabilities=("docs.read",))

    error = await _connection_required_event(tool_under_test, user_id=member)
    public = event_to_public_dict(error)["content"]

    assert public["error_type"] == CONNECTION_REQUIRED_ERROR_TYPE
    assert public["error_category"] == "tool_auth"
    assert public["error_message"] != TOOL_FAILURE_USER_MESSAGE
    assert public["connection_required"] == [
        {
            "account_label": None,
            "capabilities": "docs.read",
            "connection_id": None,
            "owner": "user",
            "provider_display_name": "Acme Docs",
            "provider_id": drive.provider_id,
            "reason": "not_connected",
        },
        {
            "account_label": "member@example.com",
            "capabilities": "docs.read docs.metadata",
            "connection_id": wiki_connection,
            "owner": "user",
            "provider_display_name": "Acme Docs",
            "provider_id": wiki.provider_id,
            "reason": "missing_capabilities",
        },
    ]


async def test_a_malformed_connection_payload_is_not_projected_as_a_card(
    providers: list[IntegrationManifest], make_tool: Any
) -> None:
    tool_under_test = make_tool(Connection(providers[0].provider_id, capabilities=["docs.read"], owner="user"))
    error = await _connection_required_event(tool_under_test, user_id=_member())
    content = dict(error.content)
    error_info = dict(content["error_info"])
    [entry] = error_info["details"]["connection_required"]
    error_info["details"] = {"connection_required": [{**entry, "reason": "scope_missing"}]}
    content["error_info"] = error_info

    public = event_to_public_dict(dataclasses.replace(error, content=content))["content"]

    assert "connection_required" not in public
