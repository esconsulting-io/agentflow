"""A changed OAuth client must force every connected user to reconnect.

Each user's credential stores the client it was issued for and refresh reuses it,
so a client change that left credentials active would keep users on the old client.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
import json
from typing import Any
import uuid

import httpx
import pytest
import sqlalchemy as sa

from framework.database.connection import get_database, set_current_tenant
from framework.mcp.oauth_flow import (
    McpOauthFlowError,
    _DiscoveredAuthorizationServer,
    exchange_authorization_pending_completion,
    start_authorization,
)
from framework.mcp.service import (
    OAUTH_FLOW_FAILURE_CLIENT_SETUP_CHANGED,
    STORED_OAUTH_SECRET_REQUIRES_REPLACEMENT,
    McpService,
    McpServiceError,
)
from framework.oauth.flow_states import state_hash
from framework.utils.datetime_utils import utc_now_aware
from framework.utils.encryption import get_encryption_service
from tests.fixtures.prerequisites import session_tenant

pytestmark = [pytest.mark.integration, pytest.mark.database]

ISSUER = "https://auth.client-setup.example.com"
CREDENTIAL_STATUSES = ("active", "pending_projection", "needs_reauth", "disabled")


@pytest.fixture(autouse=True)
def _encryption_key(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    yield
    get_encryption_service.cache_clear()


@pytest.fixture(autouse=True)
def _tenant_context():
    set_current_tenant(session_tenant())
    try:
        yield
    finally:
        set_current_tenant(None)


async def _create_oauth_server(*, pre_registered: bool, with_secret: bool = False):
    suffix = uuid.uuid4().hex[:12]
    client_fields: dict[str, Any] = {}
    if pre_registered:
        client_fields = {
            "oauth_issuer": ISSUER,
            "oauth_client_id": "client-original",
            "oauth_scopes": "read write",
        }
        if with_secret:
            client_fields["oauth_client_secret"] = "original-client-secret"
    return await McpService.create_server(
        name=f"client_setup_{suffix}",
        display_name=f"Client Setup {suffix}",
        endpoint_url=f"https://client-setup-{suffix}.example.com/mcp",
        auth_type="oauth",
        **client_fields,
    )


async def _seed_credentials_and_flows(server_id: str) -> dict[str, str]:
    """One user credential per status, plus one pending and one consumed connect flow."""
    db = await get_database()
    grant_ids: dict[str, str] = {}
    now = utc_now_aware()
    async with db.async_session_factory() as session:
        for status in CREDENTIAL_STATUSES:
            grant_id = str(uuid.uuid4())
            grant_ids[status] = grant_id
            await session.execute(
                sa.text("""
                    INSERT INTO mcp_credentials (
                        id, server_id, credential_scope, user_id, auth_type, encrypted_payload, status,
                        oauth_grant_id
                    )
                    VALUES (
                        :id, :server_id, 'user', :user_id, 'oauth', CAST(:payload AS jsonb), :status,
                        CAST(:grant_id AS uuid)
                    )
                """),
                {
                    "id": str(uuid.uuid4()),
                    "server_id": server_id,
                    "user_id": f"user-{status}",
                    "payload": json.dumps({"ciphertext": "fixture"}),
                    "status": status,
                    "grant_id": grant_id,
                },
            )
        for state, consumed_at in (("pending", None), ("consumed", now)):
            await session.execute(
                sa.text("""
                    INSERT INTO oauth_flow_states (
                        state_hash, flow_kind, server_id, user_id, redirect_uri, payload,
                        expires_at, consumed_at, flow_status
                    )
                    VALUES (
                        encode(sha256(convert_to(:state, 'UTF8')), 'hex'), 'mcp_server', :server_id, :user_id,
                        :redirect_uri, CAST(:payload AS jsonb), :expires_at, :consumed_at, 'pending'
                    )
                """),
                {
                    "state": f"{server_id}-{state}",
                    "server_id": server_id,
                    "user_id": f"user-flow-{state}",
                    "redirect_uri": "https://agentflow.example.com/api/v1/mcp/oauth/callback",
                    "payload": json.dumps({"ciphertext": "fixture"}),
                    "expires_at": now + timedelta(minutes=10),
                    "consumed_at": consumed_at,
                },
            )
        await session.commit()
    return grant_ids


async def _credential_statuses(server_id: str) -> dict[str, str]:
    db = await get_database()
    async with db.async_session_factory() as session:
        rows = await session.execute(
            sa.text("SELECT user_id, status FROM mcp_credentials WHERE server_id = :server_id"),
            {"server_id": server_id},
        )
        return {user_id.removeprefix("user-"): status for user_id, status in rows.all()}


async def _flow_states(server_id: str) -> dict[str, tuple[str, str | None, bool]]:
    """Flows keyed by state hash, except the seeded fixtures, which keep their ``pending``/``consumed`` labels."""
    fixture_labels = {state_hash(f"{server_id}-{label}"): label for label in ("pending", "consumed")}
    db = await get_database()
    async with db.async_session_factory() as session:
        rows = await session.execute(
            sa.text("""
                SELECT state_hash, flow_status, failure_reason, consumed_at IS NOT NULL
                FROM oauth_flow_states
                WHERE server_id = :server_id
            """),
            {"server_id": server_id},
        )
        return {
            fixture_labels.get(hashed, hashed): (flow_status, failure_reason, consumed)
            for hashed, flow_status, failure_reason, consumed in rows.all()
        }


RECONNECTED = {
    "active": "needs_reauth",
    "pending_projection": "needs_reauth",
    "needs_reauth": "needs_reauth",
    "disabled": "disabled",
}
UNCHANGED = {status: status for status in CREDENTIAL_STATUSES}
PENDING_FLOW_FAILED = {
    "pending": ("failed", OAUTH_FLOW_FAILURE_CLIENT_SETUP_CHANGED, True),
    "consumed": ("pending", None, True),
}
FLOWS_UNCHANGED = {"pending": ("pending", None, False), "consumed": ("pending", None, True)}


@pytest.mark.protected_behavior("security-0056")
@pytest.mark.parametrize(
    ("pre_registered", "with_secret", "update", "expect_reconnect"),
    [
        pytest.param(True, False, {"oauth_issuer": "https://auth2.client-setup.example.com"}, True, id="issuer"),
        pytest.param(True, False, {"oauth_client_id": "client-rotated"}, True, id="client-id"),
        pytest.param(True, False, {"oauth_scopes": "read"}, True, id="scopes"),
        pytest.param(True, False, {"oauth_scopes": None}, True, id="scopes-cleared"),
        pytest.param(True, False, {"oauth_client_secret": "rotated-client-secret"}, True, id="secret-added"),
        pytest.param(True, True, {"oauth_client_secret": "rotated-client-secret"}, True, id="secret-replaced"),
        pytest.param(True, True, {"oauth_client_secret": None}, True, id="secret-cleared"),
        pytest.param(
            True,
            True,
            {"oauth_issuer": None, "oauth_client_id": None, "oauth_scopes": None},
            True,
            id="switch-to-dynamic",
        ),
        pytest.param(
            False,
            False,
            {"oauth_issuer": ISSUER, "oauth_client_id": "client-new"},
            True,
            id="switch-to-pre-registered",
        ),
        pytest.param(True, False, {"oauth_client_secret": None}, False, id="clearing-absent-secret"),
        pytest.param(
            True,
            True,
            {"oauth_issuer": ISSUER, "oauth_client_id": "client-original", "oauth_scopes": "read write"},
            False,
            id="same-values-resent",
        ),
        pytest.param(
            True,
            True,
            {"display_name": "Renamed", "description": "New description", "icon": "🔐"},
            False,
            id="metadata-only",
        ),
    ],
)
async def test_client_setup_change_forces_reconnect_only_when_the_client_changes(
    pre_registered: bool,
    with_secret: bool,
    update: dict[str, Any],
    expect_reconnect: bool,
) -> None:
    server = await _create_oauth_server(pre_registered=pre_registered, with_secret=with_secret)
    try:
        await _seed_credentials_and_flows(server.id)

        updated = await McpService.update_server(server.id, **update)

        assert updated is not None
        for field, value in update.items():
            if field != "oauth_client_secret":
                assert getattr(updated, field) == value
        assert await _credential_statuses(server.id) == (RECONNECTED if expect_reconnect else UNCHANGED)
        assert await _flow_states(server.id) == (PENDING_FLOW_FAILED if expect_reconnect else FLOWS_UNCHANGED)
    finally:
        await McpService.delete_server(server.id)


@pytest.mark.protected_behavior("security-0060")
async def test_projection_for_a_grant_issued_before_the_client_change_cannot_activate() -> None:
    server = await _create_oauth_server(pre_registered=True)
    try:
        grant_ids = await _seed_credentials_and_flows(server.id)
        db = await get_database()
        async with db.async_session_factory() as session:
            credential_id = (
                await session.execute(
                    sa.text("SELECT id FROM mcp_credentials WHERE server_id = :server_id AND user_id = :user_id"),
                    {"server_id": server.id, "user_id": "user-pending_projection"},
                )
            ).scalar_one()

        await McpService.update_server(server.id, oauth_client_id="client-rotated")

        async with db.async_session_factory() as session:
            with pytest.raises(McpServiceError, match="changed before its projection was activated"):
                await McpService.activate_oauth_grant(
                    server_id=server.id,
                    credential_id=str(credential_id),
                    oauth_grant_id=grant_ids["pending_projection"],
                    session=session,
                )
        assert (await _credential_statuses(server.id))["pending_projection"] == "needs_reauth"
    finally:
        await McpService.delete_server(server.id)


@pytest.mark.protected_behavior("security-0055")
@pytest.mark.parametrize("field", ["oauth_issuer", "oauth_client_id"])
async def test_changing_issuer_or_client_id_rejects_a_kept_secret(field: str) -> None:
    """A stored secret must not travel to a different issuer or client."""
    server = await _create_oauth_server(pre_registered=True, with_secret=True)
    try:
        await _seed_credentials_and_flows(server.id)
        replacement = "https://auth2.client-setup.example.com" if field == "oauth_issuer" else "client-rotated"

        with pytest.raises(McpServiceError, match=STORED_OAUTH_SECRET_REQUIRES_REPLACEMENT):
            await McpService.update_server(server.id, **{field: replacement})

        persisted = await McpService.get_server(server.id)
        assert persisted is not None
        assert persisted.oauth_issuer == ISSUER
        assert persisted.oauth_client_id == "client-original"
        assert persisted.has_oauth_client_secret is True
        assert await _credential_statuses(server.id) == UNCHANGED
        assert await _flow_states(server.id) == FLOWS_UNCHANGED
    finally:
        await McpService.delete_server(server.id)


@pytest.mark.protected_behavior("security-0057")
async def test_connect_started_before_a_client_change_cannot_store_the_old_grant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Discovery can outlive the PATCH that fails the flows already pending."""
    server = await _create_oauth_server(pre_registered=True)
    started = asyncio.Event()
    release = asyncio.Event()
    redirect_uri = "https://agentflow.example.com/api/v1/mcp/oauth/callback"

    async def pause_discovery(_server_record: Any, client: Any = None) -> _DiscoveredAuthorizationServer:
        del client
        started.set()
        await release.wait()
        return _DiscoveredAuthorizationServer(
            authorization_server=ISSUER,
            authorization_endpoint=f"{ISSUER}/authorize",
            token_endpoint=f"{ISSUER}/token",
            registration_endpoint=None,
            token_endpoint_auth_methods_supported=("none",),
            scopes_supported=("read", "write"),
        )

    monkeypatch.setattr("framework.mcp.oauth_flow.discover_authorization_server", pause_discovery)
    connect = asyncio.create_task(
        start_authorization(
            server=server,
            credential_scope="user",
            user_id="user-stale-connect",
            redirect_uri=redirect_uri,
            completion_url="https://app.example.com/mcp/oauth/complete",
        )
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        await McpService.update_server(server.id, oauth_issuer="https://auth2.client-setup.example.com")
        release.set()
        started_flow = await connect

        def reject_token(request: httpx.Request) -> httpx.Response:
            raise AssertionError(f"token endpoint was contacted at {request.url}")

        current = await McpService.get_server(server.id)
        assert current is not None
        async with httpx.AsyncClient(transport=httpx.MockTransport(reject_token)) as token_client:
            with pytest.raises(McpOauthFlowError, match="client setup changed before the grant was accepted"):
                await exchange_authorization_pending_completion(
                    server=current,
                    credential_scope="user",
                    user_id="user-stale-connect",
                    code="stale-code",
                    state=started_flow.state,
                    redirect_uri=redirect_uri,
                    client=token_client,
                )

        flows = await _flow_states(server.id)
        assert flows[state_hash(started_flow.state)] == ("failed", OAUTH_FLOW_FAILURE_CLIENT_SETUP_CHANGED, True)
    finally:
        release.set()
        if not connect.done():
            await connect
        await McpService.delete_server(server.id)


@pytest.mark.protected_behavior("security-0059")
async def test_failed_client_change_leaves_server_credentials_and_flows_untouched() -> None:
    server = await _create_oauth_server(pre_registered=True)
    try:
        await _seed_credentials_and_flows(server.id)
        db = await get_database()

        async with db.async_session_factory() as session:
            await McpService.update_server(server.id, oauth_client_id="client-rotated", session=session)
            await session.rollback()

        persisted = await McpService.get_server(server.id)
        assert persisted is not None
        assert persisted.oauth_client_id == "client-original"
        assert await _credential_statuses(server.id) == UNCHANGED
        assert await _flow_states(server.id) == FLOWS_UNCHANGED
    finally:
        await McpService.delete_server(server.id)


@pytest.mark.protected_behavior("security-0058")
@pytest.mark.parametrize("explicit_resource", [None, "https://resource.example.com/shared"])
async def test_endpoint_change_requires_reconnect_when_the_oauth_resource_changes(explicit_resource):
    server = await _create_oauth_server(pre_registered=True)
    try:
        if explicit_resource is not None:
            server = await McpService.update_server(server.id, oauth_resource=explicit_resource)
        await _seed_credentials_and_flows(server.id)
        updated = await McpService.update_server(server.id, endpoint_url="https://replacement.example.com/mcp")
        assert updated.endpoint_url == "https://replacement.example.com/mcp"
        assert (updated.oauth_resource_indicator != server.oauth_resource_indicator) is (explicit_resource is None)
        assert await _credential_statuses(server.id) == (RECONNECTED if explicit_resource is None else UNCHANGED)
    finally:
        await McpService.delete_server(server.id)


@pytest.mark.parametrize(
    ("change", "explicit_resource"),
    [
        ({"oauth_issuer": "https://replacement-issuer.example.com"}, None),
        ({"oauth_resource": "https://replacement-resource.example.com/mcp"}, None),
        ({"available": False}, None),
        ({"endpoint_url": "https://replacement-endpoint.example.com/mcp"}, "https://fixed-resource.example.com/mcp"),
    ],
)
async def test_configuration_changed_during_token_exchange_cannot_accept_the_old_grant(
    monkeypatch, change, explicit_resource
):
    from framework.mcp import oauth_flow

    server = await _create_oauth_server(pre_registered=True)
    if explicit_resource is not None:
        server = await McpService.update_server(server.id, oauth_resource=explicit_resource)
    entered, release = asyncio.Event(), asyncio.Event()

    async def remote(request):
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "issuer": ISSUER,
                    "authorization_endpoint": ISSUER + "/authorize",
                    "token_endpoint": ISSUER + "/token",
                    "response_types_supported": ["code"],
                    "code_challenge_methods_supported": ["S256"],
                    "grant_types_supported": ["authorization_code", "refresh_token"],
                },
            )
        assert str(request.url) == ISSUER + "/token"
        entered.set()
        await release.wait()
        return httpx.Response(200, json={"access_token": "old-configuration-token", "token_type": "Bearer"})

    async def fixture_url(value):
        assert value.startswith(ISSUER + "/")
        return value

    monkeypatch.setattr(oauth_flow, "assert_url_fetch_allowed", fixture_url)
    task = None
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(remote)) as client:
            flow = await start_authorization(
                server=server,
                credential_scope="user",
                user_id="changing-config-user",
                redirect_uri="https://app.example.com/callback",
                completion_url="https://app.example.com/complete",
                client=client,
            )
            task = asyncio.create_task(
                exchange_authorization_pending_completion(
                    server=server,
                    credential_scope="user",
                    user_id="changing-config-user",
                    code="approved-code",
                    state=flow.state,
                    redirect_uri="https://app.example.com/callback",
                    client=client,
                )
            )
            await asyncio.wait_for(entered.wait(), 5)
            # Changing an admin setting must not wait for the provider to return this user's token.
            await asyncio.wait_for(McpService.update_server(server.id, **change), 5)
            release.set()
            with pytest.raises(McpOauthFlowError, match="configuration changed before the grant was accepted"):
                await task
        assert (
            await McpService.get_runtime_credential(
                server_id=server.id, credential_scope="user", user_id="changing-config-user"
            )
            is None
        )
        assert (await _flow_states(server.id))[state_hash(flow.state)] == (
            "failed",
            OAUTH_FLOW_FAILURE_CLIENT_SETUP_CHANGED,
            True,
        )
    finally:
        release.set()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        await McpService.delete_server(server.id)
