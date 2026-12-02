"""Connection lifecycle audit events, the "needs attention" notice, and rate-limit handling in the client.

Connections are made through the real API and broker against PostgreSQL; only the provider's HTTP endpoints are
faked.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Iterator
import json
import os
from typing import Any
from urllib.parse import parse_qs, urlsplit
import uuid

from fastapi import FastAPI
import httpx
import pytest
import pytest_asyncio
import sqlalchemy as sa

from app.api_errors import ApiError, api_error_handler
from app.endpoints import connections as connections_endpoints
from framework.connections import oauth_broker
from framework.connections.oauth_broker import ConnectionReauthRequiredError, fresh_connection_secret
from framework.connections.requirements import Connection
from framework.connections.store import get_connection
from framework.context.tool_context import clear_context
from framework.database.connection import get_database, set_current_tenant
from framework.decorators.tool import tool
from framework.integrations.manifests import CONNECTION_PROVIDERS, IntegrationManifest
from framework.models.executable import EventType
from framework.registry import tool_registry
from framework.tools.runtime_context import ToolRuntimeContext, build_tool_runtime_context
from tests.fixtures.connections import API_BASE, AUTH_HOST, COMPLETION_URL, FakeProvider
from tests.fixtures.principals import authenticated_principal_fixture, set_full_context_fixture
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.regression, pytest.mark.asyncio]

TENANT = os.getenv("TENANT", "syncly")
EMPTY_ATTENTION = {"count": 0, "items": [], "integration_items": [], "integration_has_more": False}


@pytest.fixture(autouse=True)
def _tenant_context() -> Iterator[None]:
    set_current_tenant(TENANT)
    try:
        yield
    finally:
        clear_context()
        set_current_tenant(None)
        oauth_broker._reset_local_refresh_locks_for_testing()


class Member:
    def __init__(self, client: httpx.AsyncClient, user_id: str) -> None:
        self.client = client
        self.user_id = user_id


@pytest_asyncio.fixture
async def member(fake_provider: FakeProvider) -> AsyncIterator[Member]:
    del fake_provider
    principal = authenticated_principal_fixture(
        user_id=RealTestDataFactory.create_unique_id("connections-lifecycle"), tenant_name=TENANT
    )
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(connections_endpoints.router, prefix="/api/v1")
    app.dependency_overrides[connections_endpoints.get_current_user] = lambda: principal
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver/api/v1") as client:
        yield Member(client, principal.user_id)


def _route(monkeypatch: pytest.MonkeyPatch, handler: Callable[[httpx.Request], httpx.Response]) -> None:
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        "framework.connections.oauth_broker.oauth_http_client",
        lambda: httpx.AsyncClient(transport=transport, follow_redirects=False),
    )
    monkeypatch.setattr("framework.connections.runtime.connection_http_transport", lambda: transport)


async def _connect(member: Member, provider: IntegrationManifest) -> dict[str, Any]:
    started = await member.client.post(
        "/connections/oauth-flows",
        json={"provider_id": provider.provider_id, "capabilities": ["docs.read"], "completion_url": COMPLETION_URL},
    )
    assert started.status_code == 201, started.text
    flow_id = parse_qs(urlsplit(started.json()["authorization_url"]).query)["state"][0]
    completed = await member.client.post(f"/connections/oauth-flows/{flow_id}/complete", json={"code": "code-1"})
    assert completed.status_code == 200, completed.text
    return completed.json()


async def _audit(connection_id: str) -> list[Any]:
    async with (await get_database()).async_session_factory() as session:
        result = await session.execute(
            sa.text(
                'SELECT action, actor_user_id, actor_principal_type, resource_type, "before", "after" '
                "FROM admin_audit_events WHERE resource_id = :id ORDER BY created_at, action"
            ),
            {"id": connection_id},
        )
        return list(result)


async def _record(connection_id: str) -> Any:
    async with (await get_database()).async_session_factory() as session:
        record = await get_connection(session, connection_id=connection_id)
    assert record is not None
    return record


async def test_connect_refresh_and_disconnect_are_audited_without_secrets(
    connection_provider: IntegrationManifest, fake_provider: FakeProvider, member: Member
) -> None:
    summary = await _connect(member, connection_provider)
    await fresh_connection_secret(await _record(summary["id"]), force=True)

    disconnected = await member.client.delete(f"/connections/{summary['id']}")

    assert disconnected.status_code == 200 and disconnected.json()["revocation"] == "revoked"
    events = await _audit(summary["id"])
    assert [event.action for event in events] == [
        "connection.connected",
        "connection.refreshed",
        "connection.disconnected",
    ]
    assert {(event.actor_user_id, event.actor_principal_type, event.resource_type) for event in events} == {
        (member.user_id, "user", "connection")
    }
    connected, refreshed, removed = events
    assert connected.after == {
        "provider_id": connection_provider.provider_id,
        "external_account_id": "acct-1",
        "capabilities": ["docs.read"],
        "scopes": ["profile", "docs:read"],
        "offline": True,
    }
    assert refreshed.before == {"secret_version": 1}
    assert refreshed.after["secret_version"] == 2 and refreshed.after["rotated_refresh_token"] is True
    assert removed.after is None and removed.before["provider_id"] == connection_provider.provider_id
    serialized = json.dumps([[event.before, event.after] for event in events], default=str)
    assert "access-" not in serialized and "refresh-" not in serialized
    assert fake_provider.revoked


async def test_a_failed_revocation_is_audited_after_the_disconnect(
    connection_provider: IntegrationManifest,
    fake_provider: FakeProvider,
    member: Member,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    summary = await _connect(member, connection_provider)

    def revocation_down(request: httpx.Request) -> httpx.Response:
        if str(request.url) == f"{AUTH_HOST}/revoke":
            return httpx.Response(503)
        return fake_provider.handle(request)

    _route(monkeypatch, revocation_down)
    disconnected = await member.client.delete(f"/connections/{summary['id']}")

    assert disconnected.json()["revocation"] == "failed"
    events = await _audit(summary["id"])
    assert [event.action for event in events] == [
        "connection.connected",
        "connection.disconnected",
        "connection.revocation_failed",
    ]
    assert events[-1].after == {
        "provider_id": connection_provider.provider_id,
        "revocation_endpoint": f"{AUTH_HOST}/revoke",
    }


async def test_a_dead_grant_is_audited_and_shown_as_needing_attention(
    connection_provider: IntegrationManifest, fake_provider: FakeProvider, member: Member
) -> None:
    summary = await _connect(member, connection_provider)
    assert (await member.client.get("/connections/attention")).json() == EMPTY_ATTENTION
    fake_provider.reject_refresh = "invalid_grant"

    with pytest.raises(ConnectionReauthRequiredError):
        await fresh_connection_secret(await _record(summary["id"]), force=True)

    events = await _audit(summary["id"])
    assert [event.action for event in events] == ["connection.connected", "connection.needs_reauth"]
    assert events[-1].before == {"status": "active"}
    assert events[-1].after == {"status": "needs_reauth", "error_code": "invalid_grant"}

    attention = (await member.client.get("/connections/attention")).json()
    assert attention["count"] == 1
    assert attention["integration_items"] == [] and attention["integration_has_more"] is False
    [item] = attention["items"]
    assert item["connection_id"] == summary["id"]
    assert item["provider_display_name"] == "Acme Docs"
    assert item["account_label"] == "member@example.com"
    assert item["reason"] == "needs_reauth" and item["error_code"] == "invalid_grant"

    fake_provider.reject_refresh = None
    reconnected = await _connect(member, connection_provider)
    assert reconnected["id"] == summary["id"] and reconnected["status"] == "active"
    assert (await member.client.get("/connections/attention")).json() == EMPTY_ATTENTION


@pytest.fixture
def limited_tool(connection_provider: IntegrationManifest) -> Iterator[Any]:
    name = f"connections_limited_{uuid.uuid4().hex[:8]}"

    @tool(
        name=name,
        auth="internal",
        requires=[Connection(connection_provider.provider_id, capabilities=["docs.read"], owner="user")],
    )
    async def read_limited(*, runtime: ToolRuntimeContext) -> dict[str, Any]:
        """Read a rate-limited Acme resource."""
        response = await runtime.connections.client(connection_provider.provider_id).get("/limited")
        return {"status": response.status_code}

    try:
        yield read_limited
    finally:
        registered = tool_registry._tools_by_name.pop(name, None)
        if registered is not None:
            tool_registry._tools_by_id.pop(registered.id, None)


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    recorded: list[float] = []

    async def record(seconds: float) -> None:
        recorded.append(seconds)

    monkeypatch.setattr("framework.connections.runtime._sleep", record)
    return recorded


def _scripted(
    monkeypatch: pytest.MonkeyPatch, fake_provider: FakeProvider, responses: list[httpx.Response]
) -> list[httpx.Request]:
    sent: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if str(request.url) == f"{API_BASE}/limited":
            sent.append(request)
            return responses.pop(0)
        return fake_provider.handle(request)

    _route(monkeypatch, handle)
    return sent


async def _run(tool_function: Any, *, user_id: str) -> tuple[Any, dict[str, Any] | None]:
    set_full_context_fixture(bearer_token=None, tenant_id=TENANT, user_id=user_id)
    runtime = build_tool_runtime_context(call_id=f"call_{uuid.uuid4().hex[:12]}", tenant_id=TENANT, user_id=user_id)
    events = [event async for event in tool_function.get().run(input="{}", runtime=runtime)]
    errors = [event for event in events if event.type == EventType.ERROR]
    if errors:
        return None, errors[0].content
    [end] = [event for event in events if event.type == EventType.END]
    return end.content["result"], None


async def test_a_rate_limited_request_waits_for_retry_after_and_retries(
    connection_provider: IntegrationManifest,
    fake_provider: FakeProvider,
    member: Member,
    limited_tool: Any,
    waits: list[float],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _connect(member, connection_provider)
    sent = _scripted(
        monkeypatch,
        fake_provider,
        [
            httpx.Response(429, headers={"Retry-After": "3"}),
            httpx.Response(429),
            httpx.Response(200, json={}),
        ],
    )

    result, error = await _run(limited_tool, user_id=member.user_id)

    assert error is None, error
    assert result == {"status": 200}
    assert waits == [3.0, 2.0]
    assert len(sent) == 3
    assert {request.headers["X-Acme-Version"] for request in sent} == {"2026-01-01"}


async def test_rate_limiting_beyond_the_policy_fails_with_the_wait(
    connection_provider: IntegrationManifest,
    fake_provider: FakeProvider,
    member: Member,
    limited_tool: Any,
    waits: list[float],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _connect(member, connection_provider)
    _scripted(monkeypatch, fake_provider, [httpx.Response(429, headers={"Retry-After": "120"})])

    result, error = await _run(limited_tool, user_id=member.user_id)

    assert result is None and error is not None
    assert error["error_type"] == "CONNECTION_RATE_LIMITED"
    assert error["error_info"]["details"]["retry_after_seconds"] == 120
    assert waits == []

    _scripted(monkeypatch, fake_provider, [httpx.Response(429, headers={"Retry-After": "1"}) for _ in range(3)])
    result, error = await _run(limited_tool, user_id=member.user_id)

    assert result is None and error is not None and error["error_type"] == "CONNECTION_RATE_LIMITED"
    assert waits == [1.0, 1.0]


async def test_a_forbidden_response_is_rate_limited_only_with_a_rate_limit_signal(
    connection_provider: IntegrationManifest,
    fake_provider: FakeProvider,
    member: Member,
    limited_tool: Any,
    waits: list[float],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _connect(member, connection_provider)
    _scripted(
        monkeypatch,
        fake_provider,
        [httpx.Response(403, headers={"Retry-After": "2"}), httpx.Response(403, json={"message": "Forbidden"})],
    )

    result, error = await _run(limited_tool, user_id=member.user_id)

    assert error is None, error
    assert result == {"status": 403}
    assert waits == [2.0]


async def test_an_account_of_a_provider_that_is_no_longer_offered_can_only_be_disconnected(
    connection_provider: IntegrationManifest,
    fake_provider: FakeProvider,
    member: Member,
    limited_tool: Any,
) -> None:
    summary = await _connect(member, connection_provider)
    provider_id = connection_provider.provider_id
    fake_provider.reject_refresh = "invalid_grant"
    with pytest.raises(ConnectionReauthRequiredError):
        await fresh_connection_secret(await _record(summary["id"]), force=True)
    CONNECTION_PROVIDERS.pop(provider_id)

    listed = await member.client.get("/connections")

    assert listed.status_code == 200, listed.text
    [row] = listed.json()
    assert row["id"] == summary["id"]
    assert row["status"] == "provider_disabled"
    assert row["provider_display_name"] == provider_id
    assert row["actions"] == ["disconnect"]
    assert (await member.client.get("/connections/attention")).json() == EMPTY_ATTENTION

    result, error = await _run(limited_tool, user_id=member.user_id)
    assert result is None and error is not None
    assert error["error_type"] == "CONNECTION_REQUIRED"
    [missing] = error["error_info"]["details"]["connection_required"]
    assert missing["reason"] == "provider_disabled" and missing["provider_display_name"] == provider_id

    disconnected = await member.client.delete(f"/connections/{summary['id']}")

    assert disconnected.status_code == 200, disconnected.text
    assert disconnected.json() == {"connection_id": summary["id"], "revocation": "not_attempted"}
    assert (await member.client.get("/connections")).json() == []
    assert fake_provider.revoked == []
    assert [event.action for event in await _audit(summary["id"])] == [
        "connection.connected",
        "connection.needs_reauth",
        "connection.disconnected",
    ]
