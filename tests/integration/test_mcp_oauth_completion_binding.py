"""MCP OAuth grants are accepted only for the authenticated user who started the flow.

The provider callback is unauthenticated, so it only hands the code to the app; the app completes the flow
with an authenticated request. A victim lured into authorizing an attacker's flow completes it as themselves,
which the binding rejects, so the victim's grant never lands under the attacker.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit
import uuid

from fastapi import FastAPI
import httpx
import pytest
import pytest_asyncio
import sqlalchemy as sa

from app.api_errors import ApiError, api_error_handler
from app.endpoints import mcp_servers
from app.middleware.auth0_middleware import get_current_user
from config.settings import settings
from framework.database.connection import get_database, set_current_tenant
from framework.mcp.client import McpDiscoveryResult
from framework.mcp.oauth_flow import _DiscoveredAuthorizationServer
from framework.mcp.service import McpService
from framework.utils.encryption import get_encryption_service
from tests.fixtures.prerequisites import session_tenant
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]

ISSUER = "https://auth.binding.example.com"
CALLBACK_URL = "https://agentflow.binding.example.com/api/v1/mcp/oauth/callback"
COMPLETION_URL = "https://app.binding.example.com/mcp/oauth/complete"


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


class _Provider:
    """The OAuth provider's token endpoint; records every exchanged code."""

    def __init__(self) -> None:
        self.exchanged_codes: list[str] = []
        self.requires_issuer = False

    def handle(self, request: httpx.Request) -> httpx.Response:
        assert str(request.url) == f"{ISSUER}/token"
        form = parse_qs(request.content.decode())
        self.exchanged_codes.append(form["code"][0])
        return httpx.Response(
            200,
            json={"access_token": f"access-{form['code'][0]}", "token_type": "Bearer", "expires_in": 3600},
        )


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch) -> _Provider:
    provider = _Provider()

    async def discover(_server: Any, client: Any = None) -> _DiscoveredAuthorizationServer:
        del client
        return _DiscoveredAuthorizationServer(
            authorization_server=ISSUER,
            authorization_endpoint=f"{ISSUER}/authorize",
            token_endpoint=f"{ISSUER}/token",
            registration_endpoint=None,
            token_endpoint_auth_methods_supported=("none",),
            scopes_supported=("read",),
            authorization_response_iss_parameter_supported=provider.requires_issuer,
        )

    async def discover_mcp(endpoint_url: str, **_kwargs: Any) -> McpDiscoveryResult:
        del endpoint_url
        return McpDiscoveryResult(
            server_name="binding", server_version=None, protocol_version="2025-06-18", tools=[], catalog_digest="0"
        )

    async def guarded(url: str, *, field_name: str) -> str:
        del field_name
        return url

    monkeypatch.setattr("framework.mcp.oauth_flow.discover_authorization_server", discover)
    monkeypatch.setattr("framework.mcp.oauth_flow._guarded_url", guarded)
    monkeypatch.setattr(
        "framework.mcp.oauth_flow._http_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(provider.handle)),
    )
    monkeypatch.setattr(McpService, "discover_url", discover_mcp)
    monkeypatch.setattr(settings, "MCP_OAUTH_PUBLIC_CALLBACK_URL", CALLBACK_URL)
    monkeypatch.setattr(settings, "MCP_OAUTH_ALLOWED_REDIRECT_ORIGINS", "https://agentflow.binding.example.com")
    monkeypatch.setattr(settings, "MCP_OAUTH_COMPLETION_ORIGINS", "https://app.binding.example.com")
    return provider


@pytest_asyncio.fixture
async def oauth_server() -> AsyncIterator[Any]:
    suffix = uuid.uuid4().hex[:12]
    server = await McpService.create_server(
        name=f"binding_{suffix}",
        display_name=f"Binding {suffix}",
        endpoint_url=f"https://binding-{suffix}.example.com/mcp",
        auth_type="oauth",
        oauth_issuer=ISSUER,
        oauth_client_id="binding-client",
        oauth_scopes="read",
    )
    try:
        yield server
    finally:
        await McpService.delete_server(server.id)


class _Browser:
    """One signed-in user's app session against AgentFlow."""

    def __init__(self, client: httpx.AsyncClient, user_id: str) -> None:
        self.client = client
        self.user_id = user_id


def _app_for(principal: Any) -> FastAPI:
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(mcp_servers.router, prefix="/api/v1")
    app.include_router(mcp_servers.oauth_callback_router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: principal
    return app


@pytest_asyncio.fixture
async def browsers(provider: _Provider) -> AsyncIterator[dict[str, _Browser]]:
    del provider
    clients: dict[str, _Browser] = {}
    opened: list[httpx.AsyncClient] = []
    for name in ("initiator", "other"):
        principal = authenticated_principal_fixture(
            user_id=f"binding-{name}-{uuid.uuid4().hex[:8]}",
            tenant_name=session_tenant(),
            token_scopes=["agentflow:admin"],
        )
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_app_for(principal)), base_url="http://testserver/api/v1"
        )
        opened.append(client)
        clients[name] = _Browser(client, principal.user_id)
    try:
        yield clients
    finally:
        for client in opened:
            await client.aclose()


async def _start(browser: _Browser, server_id: str) -> str:
    response = await browser.client.post(
        f"/mcp-servers/{server_id}/oauth-flows", json={"completion_url": COMPLETION_URL}
    )
    assert response.status_code == 201, response.text
    flow = response.json()
    authorize = urlsplit(flow["authorization_url"])
    assert parse_qs(authorize.query)["redirect_uri"] == [CALLBACK_URL]
    return flow["flow_id"]


async def _provider_redirect(browser: _Browser, flow_id: str, code: str) -> httpx.Response:
    return await browser.client.get("/mcp/oauth/callback", params={"state": flow_id, "code": code})


async def _flow_status(browser: _Browser, server_id: str, flow_id: str) -> str:
    response = await browser.client.get(f"/mcp-servers/{server_id}/oauth-flows/{flow_id}")
    assert response.status_code == 200, response.text
    return response.json()["status"]


async def _oauth_credential_owners(server_id: str) -> list[tuple[str, str]]:
    db = await get_database()
    async with db.async_session_factory() as session:
        rows = await session.execute(
            sa.text("SELECT user_id, status FROM mcp_credentials WHERE server_id = :server_id ORDER BY user_id"),
            {"server_id": server_id},
        )
        return [(row.user_id, row.status) for row in rows]


async def test_callback_hands_code_to_the_app_and_initiator_completes(
    provider: _Provider, oauth_server: Any, browsers: dict[str, _Browser]
) -> None:
    initiator = browsers["initiator"]
    flow_id = await _start(initiator, oauth_server.id)

    callback = await _provider_redirect(initiator, flow_id, "code-happy")

    assert callback.status_code == 200
    assert "frame-ancestors 'none'" in callback.headers["content-security-policy"]
    assert callback.headers["referrer-policy"] == "no-referrer"
    assert COMPLETION_URL + "#" in callback.text
    assert '"origin": "https://app.binding.example.com"' in callback.text
    assert provider.exchanged_codes == []
    assert await _oauth_credential_owners(oauth_server.id) == []
    assert await _flow_status(initiator, oauth_server.id, flow_id) == "pending"

    completed = await initiator.client.post(
        f"/mcp-servers/{oauth_server.id}/oauth-flows/{flow_id}/complete", json={"code": "code-happy"}
    )

    assert completed.status_code == 200, completed.text
    assert completed.json() == {"status": "completed"}
    assert provider.exchanged_codes == ["code-happy"]
    assert await _oauth_credential_owners(oauth_server.id) == [(initiator.user_id, "active")]
    assert await _flow_status(initiator, oauth_server.id, flow_id) == "completed"


async def test_a_different_signed_in_user_cannot_complete_the_flow(
    provider: _Provider, oauth_server: Any, browsers: dict[str, _Browser]
) -> None:
    """The attacker starts the flow; the victim authorizes it and lands in the app signed in as themselves."""
    attacker, victim = browsers["initiator"], browsers["other"]
    flow_id = await _start(attacker, oauth_server.id)
    await _provider_redirect(victim, flow_id, "victim-code")

    rejected = await victim.client.post(
        f"/mcp-servers/{oauth_server.id}/oauth-flows/{flow_id}/complete", json={"code": "victim-code"}
    )

    assert rejected.status_code == 403, rejected.text
    assert provider.exchanged_codes == []
    assert await _oauth_credential_owners(oauth_server.id) == []
    assert await _flow_status(attacker, oauth_server.id, flow_id) == "pending"


async def test_a_completed_flow_cannot_be_completed_again(
    provider: _Provider, oauth_server: Any, browsers: dict[str, _Browser]
) -> None:
    initiator = browsers["initiator"]
    flow_id = await _start(initiator, oauth_server.id)
    complete_path = f"/mcp-servers/{oauth_server.id}/oauth-flows/{flow_id}/complete"
    first = await initiator.client.post(complete_path, json={"code": "code-once"})
    assert first.status_code == 200, first.text

    replay = await initiator.client.post(complete_path, json={"code": "code-twice"})
    replayed_callback = await _provider_redirect(initiator, flow_id, "code-twice")

    assert replay.status_code == 409, replay.text
    assert replay.json()["code"] == "mcp_oauth_flow_not_pending"
    assert replayed_callback.status_code == 400
    assert provider.exchanged_codes == ["code-once"]
    assert await _oauth_credential_owners(oauth_server.id) == [(initiator.user_id, "active")]


async def test_completion_url_outside_the_allowlist_is_rejected(
    oauth_server: Any, browsers: dict[str, _Browser]
) -> None:
    response = await browsers["initiator"].client.post(
        f"/mcp-servers/{oauth_server.id}/oauth-flows",
        json={"completion_url": "https://attacker.example.net/mcp/oauth/complete"},
    )

    assert response.status_code == 422, response.text
    assert response.json()["code"] == "mcp_oauth_completion_url_invalid"


async def test_the_callback_origin_alone_does_not_admit_a_completion_url(
    oauth_server: Any, browsers: dict[str, _Browser]
) -> None:
    """Provider redirect origins and app completion origins are separate allowlists."""
    response = await browsers["initiator"].client.post(
        f"/mcp-servers/{oauth_server.id}/oauth-flows",
        json={"completion_url": "https://agentflow.binding.example.com/mcp/oauth/complete"},
    )

    assert response.status_code == 422, response.text
    assert response.json()["code"] == "mcp_oauth_completion_url_invalid"


async def test_starting_a_flow_without_completion_origins_is_a_configuration_error(
    monkeypatch: pytest.MonkeyPatch, oauth_server: Any, browsers: dict[str, _Browser]
) -> None:
    monkeypatch.setattr(settings, "MCP_OAUTH_COMPLETION_ORIGINS", "")

    response = await browsers["initiator"].client.post(
        f"/mcp-servers/{oauth_server.id}/oauth-flows", json={"completion_url": COMPLETION_URL}
    )

    assert response.status_code == 503, response.text
    assert response.json()["code"] == "mcp_oauth_not_configured"
    assert "MCP_OAUTH_COMPLETION_ORIGINS" in response.json()["message"]


@pytest.mark.parametrize("issuer", [None, "https://wrong-issuer.example.com", ISSUER + "/"])
async def test_invalid_callback_issuer_never_exchanges_the_code(
    issuer: str | None, provider: _Provider, oauth_server: Any, browsers: dict[str, _Browser]
) -> None:
    provider.requires_issuer = True
    browser = browsers["initiator"]
    flow_id = await _start(browser, oauth_server.id)
    params = {"state": flow_id, "code": "untrusted-code"}
    if issuer is not None:
        params["iss"] = issuer
    callback = await browser.client.get("/mcp/oauth/callback", params=params)
    assert callback.status_code == 400
    assert provider.exchanged_codes == []
    assert await _flow_status(browser, oauth_server.id, flow_id) == "failed"
    assert await _oauth_credential_owners(oauth_server.id) == []


async def test_required_issuer_validation_cannot_be_bypassed_at_completion(
    provider: _Provider, oauth_server: Any, browsers: dict[str, _Browser]
) -> None:
    provider.requires_issuer = True
    browser = browsers["initiator"]
    flow_id = await _start(browser, oauth_server.id)
    complete_path = f"/mcp-servers/{oauth_server.id}/oauth-flows/{flow_id}/complete"
    bypass = await browser.client.post(complete_path, json={"code": "bypass-code"})
    assert bypass.status_code == 422, bypass.text
    assert provider.exchanged_codes == []
    assert await _oauth_credential_owners(oauth_server.id) == []


async def test_matching_callback_issuer_allows_completion(
    provider: _Provider, oauth_server: Any, browsers: dict[str, _Browser]
) -> None:
    provider.requires_issuer = True
    browser = browsers["initiator"]
    flow_id = await _start(browser, oauth_server.id)
    callback = await browser.client.get(
        "/mcp/oauth/callback", params={"state": flow_id, "code": "valid-code", "iss": ISSUER}
    )
    assert callback.status_code == 200
    completed = await browser.client.post(
        f"/mcp-servers/{oauth_server.id}/oauth-flows/{flow_id}/complete", json={"code": "valid-code"}
    )
    assert completed.status_code == 200, completed.text
    assert provider.exchanged_codes == ["valid-code"]


async def test_callback_and_completion_configuration_derive_from_public_origins(
    monkeypatch: pytest.MonkeyPatch, oauth_server: Any, browsers: dict[str, _Browser]
) -> None:
    from config import settings as deployment_settings

    monkeypatch.setattr(settings, "MCP_OAUTH_PUBLIC_CALLBACK_URL", "")
    monkeypatch.setattr(settings, "MCP_OAUTH_ALLOWED_REDIRECT_ORIGINS", "")
    monkeypatch.setattr(settings, "MCP_OAUTH_COMPLETION_ORIGINS", "")
    monkeypatch.setattr(settings, "AGENT_MCP_PUBLIC_BASE_URL", "https://agentflow.binding.example.com")
    monkeypatch.setattr(deployment_settings, "WEB_BASE_URL", "https://{tenant}.binding.example.com")
    completion_url = f"https://{session_tenant()}.binding.example.com/mcp/oauth/complete"
    browser = browsers["initiator"]
    response = await browser.client.post(
        f"/mcp-servers/{oauth_server.id}/oauth-flows", json={"completion_url": completion_url}
    )
    assert response.status_code == 201, response.text
    assert parse_qs(urlsplit(response.json()["authorization_url"]).query)["redirect_uri"] == [CALLBACK_URL]
    rejected = await browser.client.post(
        f"/mcp-servers/{oauth_server.id}/oauth-flows", json={"completion_url": COMPLETION_URL}
    )
    assert rejected.status_code == 422
    assert rejected.json()["code"] == "mcp_oauth_completion_url_invalid"


async def test_cimd_document_is_public_and_matches_configured_callback(browsers: dict[str, _Browser]):
    response = await browsers["initiator"].client.get("/mcp/oauth/client-metadata")
    assert response.status_code == 200
    document = response.json()
    assert document["client_id"] == "https://agentflow.binding.example.com/api/v1/mcp/oauth/client-metadata"
    assert document["redirect_uris"] == [CALLBACK_URL]
    assert document["token_endpoint_auth_method"] == "none"
    assert "client_secret" not in document


async def test_late_claim_gets_processing_window_without_allowing_a_second_code(
    browsers, oauth_server, provider, monkeypatch
):
    from framework.mcp import oauth_flow
    from framework.oauth.flow_states import DELETE_EXPIRED_BATCH
    from framework.utils.datetime_utils import utc_now_aware

    browser = browsers["initiator"]
    flow = await _start(browser, oauth_server.id)
    original_deadline = utc_now_aware() + timedelta(seconds=1)
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        await session.execute(
            sa.text(
                "UPDATE oauth_flow_states SET expires_at=:expires "
                "WHERE state_hash=encode(sha256(convert_to(:state,'UTF8')),'hex')"
            ),
            {"expires": original_deadline, "state": flow},
        )
    entered, release = asyncio.Event(), asyncio.Event()

    async def exchange(request):
        entered.set()
        await release.wait()
        return provider.handle(request)

    monkeypatch.setattr(oauth_flow, "_http_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(exchange)))
    task = asyncio.create_task(
        browser.client.post(f"/mcp-servers/{oauth_server.id}/oauth-flows/{flow}/complete", json={"code": "late-claim"})
    )
    try:
        await asyncio.wait_for(entered.wait(), 5)
        async with db.async_session_factory() as session, session.begin():
            row = (
                await session.execute(
                    sa.text(
                        "SELECT consumed_at,expires_at FROM oauth_flow_states "
                        "WHERE state_hash=encode(sha256(convert_to(:state,'UTF8')),'hex')"
                    ),
                    {"state": flow},
                )
            ).one()
            assert row.expires_at == row.consumed_at + timedelta(seconds=oauth_flow.OAUTH_STATE_TTL_SECONDS)
        # The reaper reads the database clock, so wait until the unclaimed deadline has really passed.
        await asyncio.sleep((original_deadline - utc_now_aware()).total_seconds() + 0.5)
        async with db.async_session_factory() as session, session.begin():
            await session.execute(DELETE_EXPIRED_BATCH, {"limit": 1000})
        assert await _flow_status(browser, oauth_server.id, flow) == "pending"
        replay = await browser.client.post(
            f"/mcp-servers/{oauth_server.id}/oauth-flows/{flow}/complete", json={"code": "second-code"}
        )
        assert replay.status_code == 422 and replay.json()["code"] == "mcp_oauth_failed"
        release.set()
        response = await task
        assert response.status_code == 200 and response.json() == {"status": "completed"}, response.text
        assert provider.exchanged_codes == ["late-claim"]
        assert await _flow_status(browser, oauth_server.id, flow) == "completed"
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("outcome", ["complete", "supersede"])
async def test_standalone_pending_grant_status_outlives_authorization_deadline_only_for_current_grant(
    browsers, oauth_server, provider, outcome
):
    from framework.mcp.oauth_flow import (
        OAUTH_STATE_TTL_SECONDS,
        exchange_authorization_pending_completion,
    )
    from framework.mcp.projection_refresh import refresh_user_projection
    from framework.oauth.flow_states import DELETE_EXPIRED_BATCH
    from framework.utils.datetime_utils import utc_now_aware

    browser = browsers["initiator"]
    flow = await _start(browser, oauth_server.id)
    result = await exchange_authorization_pending_completion(
        server=oauth_server,
        credential_scope="user",
        user_id=browser.user_id,
        code="pending-standalone",
        state=flow,
        redirect_uri=CALLBACK_URL,
    )
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        await session.execute(
            sa.text(
                "UPDATE oauth_flow_states SET expires_at=:expires "
                "WHERE state_hash=encode(sha256(convert_to(:state,'UTF8')),'hex')"
            ),
            {"expires": utc_now_aware() - timedelta(seconds=1), "state": flow},
        )
        await session.execute(DELETE_EXPIRED_BATCH, {"limit": 1000})
    assert await _flow_status(browser, oauth_server.id, flow) == "pending"
    foreign = await browsers["other"].client.get(f"/mcp-servers/{oauth_server.id}/oauth-flows/{flow}")
    assert foreign.status_code == 403, foreign.text
    if outcome == "complete":
        await refresh_user_projection(
            server=oauth_server,
            credential=result.credential,
            tenant_id=session_tenant(),
            reason="pending-status-lifecycle",
        )
        assert await _flow_status(browser, oauth_server.id, flow) == "completed"
        async with db.async_session_factory() as session, session.begin():
            expires = await session.scalar(
                sa.text(
                    "SELECT expires_at FROM oauth_flow_states "
                    "WHERE state_hash=encode(sha256(convert_to(:state,'UTF8')),'hex')"
                ),
                {"state": flow},
            )
            assert expires > utc_now_aware() + timedelta(seconds=OAUTH_STATE_TTL_SECONDS - 10)
            await session.execute(
                sa.text(
                    "UPDATE oauth_flow_states SET expires_at=:expires "
                    "WHERE state_hash=encode(sha256(convert_to(:state,'UTF8')),'hex')"
                ),
                {"expires": utc_now_aware() - timedelta(seconds=1), "state": flow},
            )
    else:
        replacement = await McpService.upsert_credential(
            server_id=oauth_server.id,
            credential_scope="user",
            user_id=browser.user_id,
            auth_type="oauth",
            status="pending_projection",
            payload=result.credential.plaintext_payload(),
        )
        assert replacement.oauth_grant_id != result.credential.oauth_grant_id
    async with db.async_session_factory() as session, session.begin():
        await session.execute(DELETE_EXPIRED_BATCH, {"limit": 1000})
    expired = await browser.client.get(f"/mcp-servers/{oauth_server.id}/oauth-flows/{flow}")
    assert expired.status_code == 404 and expired.json()["code"] == "mcp_oauth_flow_not_found"


async def test_unclaimed_expired_state_still_cannot_exchange_any_code(browsers, oauth_server, provider):
    from framework.utils.datetime_utils import utc_now_aware

    browser = browsers["initiator"]
    flow = await _start(browser, oauth_server.id)
    async with (await get_database()).async_session_factory() as session, session.begin():
        await session.execute(
            sa.text(
                "UPDATE oauth_flow_states SET expires_at=:expires "
                "WHERE state_hash=encode(sha256(convert_to(:state,'UTF8')),'hex')"
            ),
            {"expires": utc_now_aware() - timedelta(seconds=1), "state": flow},
        )
    rejected = await browser.client.post(
        f"/mcp-servers/{oauth_server.id}/oauth-flows/{flow}/complete", json={"code": "late-code"}
    )
    assert rejected.status_code == 404 and rejected.json()["code"] == "mcp_oauth_flow_not_found"
    assert provider.exchanged_codes == []


@pytest.mark.parametrize(
    "failure,status,code",
    [
        # The provider could not answer: retryable, with its own code so the client can say "try again".
        ("transport", 503, "mcp_oauth_temporarily_unavailable"),
        ("timeout", 503, "mcp_oauth_temporarily_unavailable"),
        ("provider_5xx", 503, "mcp_oauth_temporarily_unavailable"),
        # The provider answered and refused the grant, or answered nonsense: the grant failed.
        ("rejected", 422, "mcp_oauth_failed"),
        ("malformed", 422, "mcp_oauth_failed"),
    ],
)
async def test_claimed_provider_failure_is_observable_without_failing_a_replay(
    browsers, oauth_server, provider, failure, status, code
):
    browser = browsers["initiator"]
    flow = await _start(browser, oauth_server.id)

    def fail(request):
        provider.exchanged_codes.append("failed-code")
        if failure == "transport":
            raise httpx.ConnectError("provider unavailable", request=request)
        if failure == "timeout":
            raise httpx.ReadTimeout("provider timed out", request=request)
        if failure == "provider_5xx":
            return httpx.Response(502, text="bad gateway")
        if failure == "rejected":
            return httpx.Response(400, json={"error": "invalid_grant"})
        return httpx.Response(200, json={"unexpected": "response"})

    provider.handle = fail
    rejected = await browser.client.post(
        f"/mcp-servers/{oauth_server.id}/oauth-flows/{flow}/complete", json={"code": "failed-code"}
    )
    assert (rejected.status_code, rejected.json()["code"]) == (status, code), rejected.text
    assert await _flow_status(browser, oauth_server.id, flow) == "failed"
    replay = await browser.client.post(
        f"/mcp-servers/{oauth_server.id}/oauth-flows/{flow}/complete", json={"code": "failed-code"}
    )
    assert replay.status_code == 409 and replay.json()["code"] == "mcp_oauth_flow_not_pending"
    assert provider.exchanged_codes == ["failed-code"]
    assert await _oauth_credential_owners(oauth_server.id) == []
