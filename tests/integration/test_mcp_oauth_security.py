"""OAuth discovery, minimal scopes and rejected-token recovery with real tenant state.

The provider boundary uses an in-process HTTP app. State, credentials, encryption,
access checks and refresh serialization use the production PostgreSQL paths.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit
import uuid

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
import httpx
import httpx2
import pytest
import pytest_asyncio
import sqlalchemy as sa

from agentflow_core.database.connection import get_database, set_current_tenant
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.mcp import oauth_flow, token_refresh
from agentflow_core.mcp.client import DiscoveredMcpTool, McpDiscoveryResult, _client_error
from agentflow_core.mcp.oauth_flow import McpOauthFlowError, discover_authorization_server, start_authorization
from agentflow_core.mcp.service import McpService
from agentflow_core.mcp_contract import McpToolConfiguration
from agentflow_core.tools.mcp_runtime import McpServerRequestError, McpTool
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.utils.encryption import get_encryption_service
from tests.fixtures.prerequisites import session_tenant
from tests.fixtures.principals import canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database]
ORIGIN = "https://provider.oauth-security.example.com"
ENDPOINT = ORIGIN + "/mcp"
CALLBACK = "https://agentflow.oauth-security.example.com/api/v1/mcp/oauth/callback"
USER = canonical_test_user_id("oauth-security-user")


class Provider:
    def __init__(self) -> None:
        self.issuer = ORIGIN
        self.resource = ENDPOINT
        self.challenge_scope: str | None = None
        self.reject_refreshed = False
        self.requires_issuer = False
        self.token_error: str | None = None
        self.refresh_started: asyncio.Event | None = None
        self.allow_refresh: asyncio.Event | None = None
        self.cimd_supported = False
        self.registrations: list[dict[str, Any]] = []
        self.reject_client = False
        self.refreshes: list[str] = []
        self.revocations: list[tuple[str, str]] = []
        self.authorizations: list[str | None] = []
        self.app = FastAPI()

        @self.app.post("/mcp")
        async def endpoint(request: Request) -> Response:
            self.authorizations.append(request.headers.get("authorization"))
            if request.headers.get("authorization") == "Bearer fresh-access" and not self.reject_refreshed:
                return JSONResponse({"result": "authorized"})
            challenge = f'Bearer resource_metadata="{ORIGIN}/.well-known/oauth-protected-resource/mcp"'
            if self.challenge_scope is not None:
                challenge += f', scope="{self.challenge_scope}"'
            return Response(status_code=401, headers={"WWW-Authenticate": challenge})

        @self.app.get("/.well-known/oauth-protected-resource/mcp")
        async def resource() -> dict[str, Any]:
            return {"resource": self.resource, "authorization_servers": [ORIGIN]}

        @self.app.get("/.well-known/oauth-authorization-server")
        async def metadata() -> dict[str, Any]:
            return {
                "issuer": self.issuer,
                "authorization_response_iss_parameter_supported": self.requires_issuer,
                "client_id_metadata_document_supported": self.cimd_supported,
                "authorization_endpoint": ORIGIN + "/authorize",
                "token_endpoint": ORIGIN + "/token",
                "registration_endpoint": ORIGIN + "/register",
                "revocation_endpoint": ORIGIN + "/revoke",
                "scopes_supported": ["read", "write", "admin"],
                "grant_types_supported": ["authorization_code", "refresh_token"],
            }

        @self.app.post("/register")
        async def register(request: Request) -> dict[str, Any]:
            registered = await request.json()
            self.registrations.append(registered)
            return {
                **registered,
                "client_id": f"test-client-{len(self.registrations)}",
                "client_secret": "provider-client-secret",
            }

        @self.app.post("/token")
        async def token(request: Request) -> Response:
            if self.token_error is not None:
                return JSONResponse({"error": self.token_error}, status_code=400)
            fields = parse_qs((await request.body()).decode())
            if self.reject_client:
                return JSONResponse({"error": "invalid_client"}, status_code=401)
            if "refresh_token" in fields:
                self.refreshes.append(fields["refresh_token"][0])
                if self.refresh_started is not None and self.allow_refresh is not None:
                    self.refresh_started.set()
                    await self.allow_refresh.wait()
            return JSONResponse(
                {
                    "access_token": "fresh-access",
                    "refresh_token": "fresh-refresh",
                    "token_type": "Bearer",
                    "expires_in": 3600,
                }
            )

        @self.app.post("/revoke")
        async def revoke(request: Request) -> Response:
            fields = parse_qs((await request.body()).decode())
            self.revocations.append((fields["token_type_hint"][0], fields["token"][0]))
            return Response(status_code=200)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app))


@pytest.fixture(autouse=True)
def tenant_and_encryption(monkeypatch: pytest.MonkeyPatch):
    set_current_tenant(session_tenant())
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    yield
    get_encryption_service.cache_clear()
    set_current_tenant(None)


@pytest.fixture
def oauth_provider(monkeypatch: pytest.MonkeyPatch) -> Provider:
    provider = Provider()

    async def public_url(url: str) -> str:
        return url

    monkeypatch.setattr(oauth_flow, "assert_url_fetch_allowed", public_url)
    monkeypatch.setattr(token_refresh, "assert_url_fetch_allowed", public_url)
    monkeypatch.setattr(oauth_flow, "oauth_http_client", lambda **_: provider.client())
    monkeypatch.setattr(token_refresh, "oauth_http_client", lambda **_: provider.client())
    return provider


@pytest_asyncio.fixture
async def server() -> AsyncIterator[Any]:
    suffix = uuid.uuid4().hex[:12]
    server = await McpService.create_server(
        name=f"oauth_security_{suffix}",
        display_name=f"OAuth Security {suffix}",
        endpoint_url=ENDPOINT,
        auth_type="oauth",
    )
    try:
        yield server
    finally:
        await McpService.delete_server(server.id)


@pytest.mark.parametrize(
    "configured,challenge,expected",
    [("read write", "read", ["read write"]), (None, "read", ["read"]), (None, None, None)],
)
async def test_authorization_never_requests_all_advertised_as_scopes(
    oauth_provider: Provider, server: Any, configured: str | None, challenge: str | None, expected: list[str] | None
):
    oauth_provider.challenge_scope = challenge
    if configured is not None:
        server = await McpService.update_server(server.id, oauth_scopes=configured)
    started = await start_authorization(
        server=server,
        credential_scope="user",
        user_id=USER,
        redirect_uri=CALLBACK,
        completion_url="https://app.example.com/done",
    )
    assert parse_qs(urlsplit(started.authorization_url).query).get("scope") == expected


@pytest.mark.parametrize("forged", ["issuer", "resource"])
async def test_discovery_rejects_a_forged_identity(oauth_provider: Provider, server: Any, forged: str):
    if forged == "issuer":
        oauth_provider.issuer = "https://attacker.example.com"
    else:
        oauth_provider.resource = "https://attacker.example.com/mcp"
    with pytest.raises(McpOauthFlowError, match="does not match"):
        await discover_authorization_server(server)


async def _grant(server: Any, *, legacy: bool = False, client_id: str = "test-client", status: str = "active"):
    payload = {
        "tokens": {
            "access_token": "rejected-access",
            "refresh_token": "initial-refresh",
            "token_type": "Bearer",
            "expires_at": (utc_now_aware() + timedelta(hours=1)).isoformat(),
        },
        "client_info": {"client_id": client_id, "redirect_uris": [CALLBACK], "token_endpoint_auth_method": "none"},
        "authorization_server": ORIGIN,
        "token_endpoint": ORIGIN + "/token",
        "resource": ENDPOINT,
        "grant_types_supported": ["authorization_code", "refresh_token"],
    }
    if not legacy:
        payload["revocation_endpoint"] = ORIGIN + "/revoke"
    return await McpService.upsert_credential(
        server_id=server.id,
        credential_scope="user",
        user_id=USER,
        auth_type="oauth",
        payload=payload,
        refreshable=True,
        background_safe=False,
        status=status,
    )


@pytest.mark.parametrize("legacy", [False, True])
async def test_disconnect_revokes_refresh_then_access(oauth_provider: Provider, server: Any, legacy: bool):
    credential = await _grant(server, legacy=legacy)
    assert await oauth_flow.revoke_oauth_credentials(server, [credential]) == "revoked"
    assert oauth_provider.revocations == [("refresh_token", "initial-refresh"), ("access_token", "rejected-access")]


@pytest.mark.parametrize("second_rejection", [False, True])
async def test_runtime_401_refreshes_and_replays_once(oauth_provider: Provider, server: Any, second_rejection: bool):
    credential = await _grant(server)
    discovery = McpDiscoveryResult(
        server_name="provider",
        server_version="1",
        protocol_version="2025-11-25",
        catalog_digest="a" * 64,
        tools=[
            DiscoveredMcpTool(
                remote_tool_name="write",
                title=None,
                description="Write",
                input_schema={"type": "object"},
                output_schema=None,
                digest="b" * 64,
            )
        ],
    )
    await McpService.replace_user_tool_access(
        server_id=server.id, user_id=USER, credential_grant_id=credential.oauth_grant_id, discovery=discovery
    )
    tool = McpTool(
        name="mcp_test_write",
        description="Write",
        mcp_config=McpToolConfiguration(
            server_id=server.id,
            remote_tool_name="write",
            input_schema={"type": "object"},
            output_schema=None,
            tool_digest="b" * 64,
            catalog_status="active",
        ),
        require_approval=False,
    )
    oauth_provider.reject_refreshed = second_rejection
    runtime = build_tool_runtime_context(
        call_id="oauth-retry",
        tenant_id=session_tenant(),
        user_id=USER,
        request_context=RuntimeContext(memory_enabled=True, interactive_client=True),
    )

    async def request(_client: Any, connected_server: Any, headers: dict[str, str]):
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=oauth_provider.app)) as client:
            response = await client.post(connected_server.endpoint_url, headers=headers)
            try:
                response.raise_for_status()
            except httpx2.HTTPStatusError as exc:
                raise _client_error("MCP request rejected", exc) from exc
            return response.json()

    if second_rejection:
        with pytest.raises(McpServerRequestError) as rejected:
            await tool.request_server(request, runtime=runtime, execution_timeout=tool.execution_timeout)
        assert isinstance(rejected.value.error, token_refresh.McpReauthRequiredError)
    else:
        assert await tool.request_server(request, runtime=runtime, execution_timeout=tool.execution_timeout) == {
            "result": "authorized"
        }
    assert oauth_provider.refreshes == ["initial-refresh"]
    assert oauth_provider.authorizations == ["Bearer rejected-access", "Bearer fresh-access"]
    persisted = await McpService.get_credential(server_id=server.id, credential_id=credential.id, user_id=USER)
    assert persisted.status == ("needs_reauth" if second_rejection else "active")


async def test_concurrent_users_share_one_encrypted_dynamic_registration(oauth_provider: Provider, server: Any):
    async def connect(user_id: str):
        return await start_authorization(
            server=server,
            credential_scope="user",
            user_id=user_id,
            redirect_uri=CALLBACK,
            completion_url="https://app.example.com/done",
        )

    first, second = await asyncio.gather(connect("first-user"), connect("second-user"))
    assert len(oauth_provider.registrations) == 1
    assert parse_qs(urlsplit(first.authorization_url).query)["client_id"] == ["test-client-1"]
    assert parse_qs(urlsplit(second.authorization_url).query)["client_id"] == ["test-client-1"]
    async with (await get_database()).async_session_factory() as session:
        rows = (
            (
                await session.execute(
                    sa.text(
                        "SELECT encrypted_payload, client_key FROM mcp_registered_oauth_clients "
                        "WHERE server_id = :server_id"
                    ),
                    {"server_id": server.id},
                )
            )
            .mappings()
            .all()
        )
    assert len(rows) == 1
    assert "provider-client-secret" not in str(rows[0])
    from agentflow_core.credential_binding import secret_associated_data

    assert (
        oauth_flow.decrypt_mcp_credential_payload(
            rows[0]["encrypted_payload"],
            associated_data=secret_associated_data("mcp_registration", server.id, rows[0]["client_key"]),
        )["client_info"]["client_secret"]
        == "provider-client-secret"
    )


async def test_cimd_uses_public_document_without_dynamic_registration(oauth_provider: Provider, server: Any):
    oauth_provider.cimd_supported = True
    started = await start_authorization(
        server=server,
        credential_scope="user",
        user_id=USER,
        redirect_uri=CALLBACK,
        completion_url="https://app.example.com/done",
    )
    assert parse_qs(urlsplit(started.authorization_url).query)["client_id"] == [
        "https://agentflow.oauth-security.example.com/api/v1/mcp/oauth/client-metadata"
    ]
    assert oauth_provider.registrations == []


async def test_invalid_client_discards_only_rejected_registration_and_next_connect_registers_again(
    oauth_provider: Provider,
    server: Any,
):
    started = await start_authorization(
        server=server,
        credential_scope="user",
        user_id=USER,
        redirect_uri=CALLBACK,
        completion_url="https://app.example.com/done",
    )
    oauth_provider.reject_client = True
    with pytest.raises(McpOauthFlowError, match="invalid_client"):
        await oauth_flow.exchange_authorization_pending_completion(
            server=server,
            credential_scope="user",
            user_id=USER,
            code="valid-code",
            state=started.state,
            redirect_uri=CALLBACK,
        )
    oauth_provider.reject_client = False
    restarted = await start_authorization(
        server=server,
        credential_scope="user",
        user_id=USER,
        redirect_uri=CALLBACK,
        completion_url="https://app.example.com/done",
    )
    assert len(oauth_provider.registrations) == 2
    assert parse_qs(urlsplit(restarted.authorization_url).query)["client_id"] == ["test-client-2"]


async def test_discovery_preserves_issuer_response_requirement(oauth_provider: Provider, server: Any):
    oauth_provider.requires_issuer = True
    discovered = await discover_authorization_server(server)
    assert discovered.authorization_response_iss_parameter_supported is True


async def test_refresh_invalid_client_invalidates_cached_registration_before_reconnect(
    oauth_provider: Provider, server: Any
):
    await start_authorization(
        server=server,
        credential_scope="user",
        user_id=USER,
        redirect_uri=CALLBACK,
        completion_url="https://app.example.com/done",
    )
    credential = await _grant(server, client_id="test-client-1")
    oauth_provider.token_error = "invalid_client"
    with pytest.raises(token_refresh.McpReauthRequiredError):
        await token_refresh.refresh_oauth_credential(server=server, credential=credential, reason="runtime_401")
    oauth_provider.token_error = None
    restarted = await start_authorization(
        server=server,
        credential_scope="user",
        user_id=USER,
        redirect_uri=CALLBACK,
        completion_url="https://app.example.com/done",
    )
    assert len(oauth_provider.registrations) == 2
    assert parse_qs(urlsplit(restarted.authorization_url).query)["client_id"] == ["test-client-2"]
    persisted = await McpService.get_credential(server_id=server.id, credential_id=credential.id, user_id=USER)
    assert persisted.status == "needs_reauth"


async def _wait_for_refresh_lock_waiter(credential):
    async with asyncio.timeout(10):
        while True:
            async with (await get_database()).async_session_factory() as session:
                waiting = (
                    await session.execute(
                        sa.text("""
                    SELECT EXISTS (
                        SELECT 1 FROM pg_locks
                        WHERE locktype = 'advisory' AND NOT granted
                          AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
                          AND objid = (hashtext(:key)::bigint & 4294967295)::oid
                    )
                """),
                        {"key": token_refresh.oauth_refresh_lock_key(credential)},
                    )
                ).scalar_one()
            if waiting:
                return
            await asyncio.sleep(0)


@pytest.mark.protected_behavior("security-0435")
@pytest.mark.protected_behavior("security-0436")
@pytest.mark.protected_behavior("security-0437")
@pytest.mark.protected_behavior("security-0443")
async def test_database_lock_single_flights_concurrent_rejected_token_refreshes(
    oauth_provider: Provider, server: Any, monkeypatch
):
    async def forbidden_redis():
        raise AssertionError("OAuth refresh ownership must not depend on Redis availability")

    monkeypatch.setattr("agentflow_core.utils.redis_pool.get_shared_redis", forbidden_redis)
    credential = await _grant(server)
    oauth_provider.refresh_started = asyncio.Event()
    oauth_provider.allow_refresh = asyncio.Event()
    first = asyncio.create_task(
        token_refresh.refresh_oauth_credential(server=server, credential=credential, reason="runtime_401")
    )
    await oauth_provider.refresh_started.wait()
    second = asyncio.create_task(
        token_refresh.refresh_oauth_credential(server=server, credential=credential, reason="runtime_401")
    )
    try:
        await _wait_for_refresh_lock_waiter(credential)
    finally:
        oauth_provider.allow_refresh.set()
    results = await asyncio.gather(first, second)
    assert oauth_provider.refreshes == ["initial-refresh"]
    assert [result.plaintext_payload()["tokens"]["access_token"] for result in results] == [
        "fresh-access",
        "fresh-access",
    ]


@pytest.mark.parametrize("target", ["credential", "server"])
async def test_disconnect_waits_for_rotation_and_revokes_latest_tokens(
    monkeypatch: pytest.MonkeyPatch,
    oauth_provider: Provider,
    server: Any,
    target: str,
):
    from agentflow_core.app.endpoints import mcp_servers
    from tests.fixtures.principals import authenticated_principal_fixture

    principal = authenticated_principal_fixture(
        user_id="oauth-admin", tenant_name=session_tenant(), token_scopes=("agentflow:admin",)
    )
    credential = await _grant(server)
    oauth_provider.refresh_started = asyncio.Event()
    oauth_provider.allow_refresh = asyncio.Event()
    refresh = asyncio.create_task(
        token_refresh.refresh_oauth_credential(server=server, credential=credential, reason="runtime_401")
    )
    await oauth_provider.refresh_started.wait()
    if target == "credential":
        delete = asyncio.create_task(mcp_servers.delete_mcp_credential(server.id, uuid.UUID(credential.id), principal))
    else:
        delete = asyncio.create_task(mcp_servers.delete_mcp_server(server.id, principal))
    try:
        await _wait_for_refresh_lock_waiter(credential)
    finally:
        oauth_provider.allow_refresh.set()
    _, response = await asyncio.gather(refresh, delete)
    assert response.status_code == 204
    assert response.headers["Mcp-Revocation-Status"] == "revoked"
    assert oauth_provider.revocations == [("refresh_token", "fresh-refresh"), ("access_token", "fresh-access")]
    assert await McpService.get_credential(server_id=server.id, credential_id=credential.id, user_id=USER) is None


async def test_rotating_refresh_cannot_overwrite_a_reconnected_grant(oauth_provider: Provider, server: Any):
    credential = await _grant(server)
    oauth_provider.refresh_started = asyncio.Event()
    oauth_provider.allow_refresh = asyncio.Event()
    refresh = asyncio.create_task(
        token_refresh.refresh_oauth_credential(server=server, credential=credential, reason="runtime_401")
    )
    await oauth_provider.refresh_started.wait()
    replacement = await _grant(server, client_id="replacement-client")
    oauth_provider.allow_refresh.set()
    with pytest.raises(token_refresh.McpTokenRefreshError, match="changed while its token was refreshing"):
        await refresh
    persisted = await McpService.get_credential(server_id=server.id, credential_id=replacement.id, user_id=USER)
    assert persisted.oauth_grant_id == replacement.oauth_grant_id
    assert persisted.plaintext_payload()["client_info"]["client_id"] == "replacement-client"


async def test_pending_discovery_refresh_preserves_pending_status_and_revocation_endpoint(
    oauth_provider: Provider, server: Any
):
    credential = await _grant(server, status="pending_projection")
    payload = credential.plaintext_payload()
    payload["tokens"]["expires_at"] = (utc_now_aware() - timedelta(minutes=1)).isoformat()
    pending = await McpService.update_credential(
        server_id=server.id,
        credential_id=credential.id,
        auth_type="oauth",
        payload=payload,
        status="pending_projection",
        refreshable=True,
        background_safe=False,
        expected_oauth_grant_id=credential.oauth_grant_id,
    )
    refreshed = await token_refresh.refresh_oauth_credential(
        server=server, credential=pending, reason="pending_discovery"
    )
    assert refreshed.status == "pending_projection"
    assert refreshed.oauth_grant_id == credential.oauth_grant_id
    assert refreshed.plaintext_payload()["tokens"]["access_token"] == "fresh-access"
    assert refreshed.plaintext_payload()["revocation_endpoint"] == ORIGIN + "/revoke"
    from agentflow_core.mcp.credentials import McpCredentialError, headers_for_credential

    stored = await McpService.get_runtime_credential(server_id=server.id, credential_scope="user", user_id=USER)
    assert stored is not None and stored.status == "pending_projection"
    with pytest.raises(McpCredentialError, match="not active"):
        headers_for_credential(
            stored,
            credential_scope="user",
            supports_async=False,
            tenant_id=session_tenant(),
            tenant_context_header=None,
        )


@pytest.mark.protected_behavior("security-0363")
@pytest.mark.protected_behavior("security-0374")
async def test_rotating_refresh_cannot_reactivate_disabled_grant(oauth_provider: Provider, server: Any):
    credential = await _grant(server)
    oauth_provider.refresh_started = asyncio.Event()
    oauth_provider.allow_refresh = asyncio.Event()
    refreshing = asyncio.create_task(
        token_refresh.refresh_oauth_credential(server=server, credential=credential, reason="runtime_401")
    )
    await oauth_provider.refresh_started.wait()
    try:
        await McpService.update_credential(
            server_id=server.id,
            credential_id=credential.id,
            auth_type="oauth",
            payload=credential.plaintext_payload(),
            status="disabled",
        )
    finally:
        oauth_provider.allow_refresh.set()
    with pytest.raises(token_refresh.McpTokenRefreshError, match="changed"):
        await refreshing
    persisted = await McpService.get_credential(server_id=server.id, credential_id=credential.id, user_id=USER)
    assert persisted.status == "disabled"
    assert persisted.plaintext_payload()["tokens"]["access_token"] == "rejected-access"

    assert not await McpService.set_oauth_grant_needs_reauth(
        server_id=server.id, credential_id=credential.id, oauth_grant_id=credential.oauth_grant_id
    )
    assert (
        await McpService.get_credential(server_id=server.id, credential_id=credential.id, user_id=USER)
    ).status == "disabled"


async def test_pending_credential_serializes_for_admin_and_self_without_exposing_tokens(
    oauth_provider: Provider, server: Any
):
    from agentflow_core.app.api_errors import ApiError, api_error_handler
    from agentflow_core.app.endpoints.mcp_servers import router
    from agentflow_core.app.middleware.auth import get_current_user
    from tests.fixtures.principals import authenticated_principal_fixture

    credential = await _grant(server, status="pending_projection")
    principal = authenticated_principal_fixture(
        user_id=USER, tenant_name=session_tenant(), token_scopes=["agentflow:admin"]
    )
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    app.add_exception_handler(ApiError, api_error_handler)
    app.dependency_overrides[get_current_user] = lambda: principal
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://api.test") as client:
        for suffix in ("", "/self"):
            response = await client.get(f"/api/v1/mcp-servers/{server.id}/credentials{suffix}")
            assert response.status_code == 200, response.text
            [listed] = response.json()
            assert (listed["id"], listed["status"]) == (credential.id, "pending_projection")
            assert "access_token" not in response.text and "encrypted_payload" not in response.text
        detail = await client.get(f"/api/v1/mcp-servers/{server.id}")
        assert detail.status_code == 200, detail.text
        assert detail.json()["credentials"][0]["status"] == "pending_projection"
