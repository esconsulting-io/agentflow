"""Members connect provider accounts through the OAuth broker, end to end over the API.

The provider's HTTP endpoints are the only fake. State signing, the single-use flow table, the token exchange,
encrypted storage, refresh and revocation run for real against PostgreSQL.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator
import hashlib
import hmac
from typing import Any
from urllib.parse import parse_qs, urlsplit
import uuid

from fastapi import FastAPI
import httpx
import pytest
import pytest_asyncio
import sqlalchemy as sa

from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.endpoints import connections as connections_endpoints
from agentflow_core.connections import oauth_broker
from agentflow_core.connections.key_provider import ConnectionSecretDecryptionError
from agentflow_core.connections.oauth_broker import ConnectionReauthRequiredError, fresh_connection_secret
from agentflow_core.connections.store import decrypt_connection_secret, get_connection
from agentflow_core.database.connection import get_database, set_current_tenant
from agentflow_core.provider_catalog.integrations import IntegrationManifest
from agentflow_core.utils.datetime_utils import utc_now_aware
from tests.fixtures.connections import AUTH_HOST, CALLBACK_URL, CLIENT_ID, COMPLETION_URL, FakeProvider
from tests.fixtures.prerequisites import session_tenant
from tests.fixtures.principals import authenticated_principal_fixture
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.regression,
    pytest.mark.asyncio,
    pytest.mark.usefixtures("bound_connection_tenant"),
]


class _Browser:
    """One signed-in member's app session against AgentFlow."""

    def __init__(self, client: httpx.AsyncClient, user_id: str) -> None:
        self.client = client
        self.user_id = user_id
        self.pkce_challenges: dict[str, str] = {}


def _app_for(principal: Any) -> FastAPI:
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(connections_endpoints.router, prefix="/api/v1")
    app.include_router(connections_endpoints.oauth_callback_router, prefix="/api/v1")
    app.dependency_overrides[connections_endpoints.get_current_user] = lambda: principal
    return app


@pytest_asyncio.fixture
async def browsers(fake_provider: FakeProvider) -> AsyncIterator[dict[str, _Browser]]:
    del fake_provider
    clients: dict[str, _Browser] = {}
    opened: list[httpx.AsyncClient] = []
    for name in ("member", "other"):
        principal = authenticated_principal_fixture(
            user_id=RealTestDataFactory.create_unique_id(f"connections-{name}"), tenant_name=session_tenant()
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


async def _start(browser: _Browser, provider: IntegrationManifest, capabilities: list[str]) -> str:
    response = await browser.client.post(
        "/connections/oauth-flows",
        json={"provider_id": provider.provider_id, "capabilities": capabilities, "completion_url": COMPLETION_URL},
    )
    assert response.status_code == 201, response.text
    flow = response.json()
    authorize = urlsplit(flow["authorization_url"])
    query = parse_qs(authorize.query)
    assert f"{authorize.scheme}://{authorize.netloc}{authorize.path}" == f"{AUTH_HOST}/authorize"
    assert query["redirect_uri"] == [CALLBACK_URL]
    assert query["client_id"] == [CLIENT_ID]
    assert query["code_challenge_method"] == ["S256"]
    assert query["access_type"] == ["offline"]
    assert query["state"] == [flow["flow_id"]]
    browser.pkce_challenges[flow["flow_id"]] = query["code_challenge"][0]
    return flow["flow_id"]


async def _complete(browser: _Browser, flow_id: str, code: str) -> httpx.Response:
    return await browser.client.post(f"/connections/oauth-flows/{flow_id}/complete", json={"code": code})


async def _connect(browser: _Browser, provider: IntegrationManifest, code: str) -> dict[str, Any]:
    flow_id = await _start(browser, provider, ["docs.read"])
    completed = await _complete(browser, flow_id, code)
    assert completed.status_code == 200, completed.text
    return completed.json()


async def _rows(provider_id: str) -> list[Any]:
    async with (await get_database()).async_session_factory() as session:
        result = await session.execute(
            sa.text(
                "SELECT id, owner_user_id, status, secret_ciphertext, key_id, is_default FROM connections "
                "WHERE provider_id = :provider_id ORDER BY created_at"
            ),
            {"provider_id": provider_id},
        )
        return list(result)


@pytest.mark.parametrize("historical_state", [False, True])
async def test_member_connects_through_the_callback_handoff(
    connection_provider: IntegrationManifest,
    fake_provider: FakeProvider,
    browsers: dict[str, _Browser],
    historical_state,
) -> None:
    member = browsers["member"]
    if historical_state:
        # Frozen pre-extraction codec: the callback/consume path must still accept an outstanding old row.
        # It replaces the whole signed state the broker mints for this flow, keeping only its tenant.
        def legacy_state(parts, *, key):
            del key
            tenant, user_id, completion_url = parts[0], member.user_id, COMPLETION_URL

            def encode(value):
                return base64.urlsafe_b64encode(value).decode().rstrip("=")

            binding = encode(hashlib.sha256(f"{user_id}\x1f{completion_url}".encode()).digest())
            unsigned = f"{tenant}.{uuid.uuid4().hex}.{binding}"
            key = hmac.new(
                b"connections-state-signing-secret",
                b"agentflow:connections:oauth-state:tenant:" + tenant.encode(),
                hashlib.sha256,
            ).digest()
            return unsigned + "." + encode(hmac.new(key, unsigned.encode(), hashlib.sha256).digest())

        with pytest.MonkeyPatch.context() as legacy_signing:
            legacy_signing.setattr(oauth_broker, "sign_state", legacy_state)
            flow_id = await _start(member, connection_provider, ["docs.read"])
    else:
        flow_id = await _start(member, connection_provider, ["docs.read"])

    # The provider's redirect carries no session, so the callback selects the tenant from the signed state alone.
    set_current_tenant(None)
    try:
        callback = await member.client.get("/connections/oauth/callback", params={"state": flow_id, "code": "code-1"})
    finally:
        set_current_tenant(session_tenant())

    assert callback.status_code == 200
    assert "frame-ancestors 'none'" in callback.headers["content-security-policy"]
    assert COMPLETION_URL + "#" in callback.text
    assert '"origin": "https://app.connections.example.com"' in callback.text
    assert fake_provider.exchanged_codes == []

    completed = await _complete(member, flow_id, "code-1")

    assert completed.status_code == 200, completed.text
    summary = completed.json()
    assert summary["label"] == "member@example.com"
    assert summary["external_account_id"] == "acct-1"
    assert summary["is_default"] is True
    assert summary["offline"] is True
    assert summary["granted_capabilities"] == ["docs.read"]
    assert summary["granted_scopes"] == ["profile", "docs:read"]
    assert fake_provider.exchanged_codes == ["code-1"]
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(fake_provider.exchanged_code_verifiers["code-1"].encode()).digest())
        .decode()
        .rstrip("=")
    )
    assert challenge == member.pkce_challenges[flow_id]
    listed = await member.client.get("/connections")
    assert [item["id"] for item in listed.json()] == [summary["id"]]
    assert (await browsers["other"].client.get("/connections")).json() == []

    [row] = await _rows(connection_provider.provider_id)
    assert row.key_id == "env-hkdf-v1"
    assert "access-" not in row.secret_ciphertext and "refresh-" not in row.secret_ciphertext


async def test_broader_granted_scopes_do_not_add_unrequested_capabilities(
    connection_provider: IntegrationManifest, fake_provider: FakeProvider, browsers: dict[str, _Browser]
) -> None:
    fake_provider.granted_scope = "profile docs:read docs:meta"

    summary = await _connect(browsers["member"], connection_provider, "code-broad")

    assert summary["granted_capabilities"] == ["docs.read"]
    assert summary["granted_scopes"] == ["profile", "docs:read", "docs:meta"]


async def _authorize_scopes(
    browser: _Browser, provider: IntegrationManifest, capabilities: list[str]
) -> tuple[str, str]:
    response = await browser.client.post(
        "/connections/oauth-flows",
        json={"provider_id": provider.provider_id, "capabilities": capabilities, "completion_url": COMPLETION_URL},
    )
    assert response.status_code == 201, response.text
    flow = response.json()
    return flow["flow_id"], parse_qs(urlsplit(flow["authorization_url"]).query)["scope"][0]


async def test_reconnecting_for_more_access_keeps_what_the_account_already_held(
    connection_provider: IntegrationManifest, fake_provider: FakeProvider, browsers: dict[str, _Browser]
) -> None:
    member = browsers["member"]
    first = await _connect(member, connection_provider, "code-read")
    assert first["granted_capabilities"] == ["docs.read"]

    flow_id, scope = await _authorize_scopes(member, connection_provider, ["docs.metadata"])
    assert scope == "profile docs:read docs:meta"
    reconnected = await _complete(member, flow_id, "code-meta")

    assert reconnected.status_code == 200, reconnected.text
    assert reconnected.json()["id"] == first["id"]
    assert reconnected.json()["granted_capabilities"] == ["docs.metadata", "docs.read"]

    fake_provider.account_id, fake_provider.account_email = "acct-2", "second@example.com"
    flow_id, scope = await _authorize_scopes(member, connection_provider, ["docs.metadata"])
    assert scope == "profile docs:read docs:meta"
    second = await _complete(member, flow_id, "code-second")

    assert second.status_code == 200, second.text
    assert second.json()["id"] != first["id"]
    assert second.json()["granted_capabilities"] == ["docs.metadata"]


async def test_a_reconnect_drops_held_access_its_grant_no_longer_covers(
    connection_provider: IntegrationManifest, fake_provider: FakeProvider, browsers: dict[str, _Browser]
) -> None:
    member = browsers["member"]
    first = await _connect(member, connection_provider, "code-read")
    flow_id, _ = await _authorize_scopes(member, connection_provider, ["docs.metadata"])

    fake_provider.granted_scope = "profile docs:meta"
    narrowed = await _complete(member, flow_id, "code-narrow")

    assert narrowed.status_code == 422, narrowed.text
    [row] = await _rows(connection_provider.provider_id)
    assert str(row.id) == first["id"]


async def test_a_flow_started_by_another_member_cannot_be_completed(
    connection_provider: IntegrationManifest, fake_provider: FakeProvider, browsers: dict[str, _Browser]
) -> None:
    """The attacker starts the flow; the victim authorizes it and lands in the app signed in as themselves."""
    attacker, victim = browsers["member"], browsers["other"]
    flow_id = await _start(attacker, connection_provider, ["docs.read"])

    rejected = await _complete(victim, flow_id, "victim-code")
    replayed_by_attacker = await _complete(attacker, flow_id, "victim-code")

    assert rejected.status_code == 403, rejected.text
    assert rejected.json()["code"] == "connection_oauth_forbidden"
    assert replayed_by_attacker.status_code == 422, replayed_by_attacker.text
    assert fake_provider.exchanged_codes == []
    assert await _rows(connection_provider.provider_id) == []


async def test_a_consumed_flow_cannot_be_replayed(
    connection_provider: IntegrationManifest, fake_provider: FakeProvider, browsers: dict[str, _Browser]
) -> None:
    member = browsers["member"]
    flow_id = await _start(member, connection_provider, ["docs.read"])
    assert (await _complete(member, flow_id, "code-once")).status_code == 200

    replay = await _complete(member, flow_id, "code-twice")
    replayed_callback = await member.client.get(
        "/connections/oauth/callback", params={"state": flow_id, "code": "code-twice"}
    )

    assert replay.status_code == 422, replay.text
    assert replayed_callback.status_code == 400
    assert fake_provider.exchanged_codes == ["code-once"]


async def test_forged_or_altered_state_is_rejected(
    connection_provider: IntegrationManifest, fake_provider: FakeProvider, browsers: dict[str, _Browser]
) -> None:
    member = browsers["member"]
    flow_id = await _start(member, connection_provider, ["docs.read"])
    tenant, nonce, binding, signature = flow_id.split(".")
    forged = f"{tenant}.{nonce}.{binding}.{'B' if signature[0] == 'A' else 'A'}{signature[1:]}"
    other_binding = f"{tenant}.{nonce}.{'A' * len(binding)}.{signature}"

    assert oauth_broker.tenant_from_connection_state(flow_id) == tenant
    for state in (forged, other_binding, f"{session_tenant()}.{uuid.uuid4().hex}"):
        # No flow is stored under these states either, so only this shows that the signature itself is checked.
        assert oauth_broker.tenant_from_connection_state(state) is None
        callback = await member.client.get("/connections/oauth/callback", params={"state": state, "code": "c"})
        assert callback.status_code == 400
        assert (await _complete(member, state, "c")).status_code == 422
    assert fake_provider.exchanged_codes == []
    assert (await _complete(member, flow_id, "real-code")).status_code == 200


async def test_provider_denial_consumes_the_flow(
    connection_provider: IntegrationManifest, fake_provider: FakeProvider, browsers: dict[str, _Browser]
) -> None:
    member = browsers["member"]
    flow_id = await _start(member, connection_provider, ["docs.read"])

    denied = await member.client.get("/connections/oauth/callback", params={"state": flow_id, "error": "access_denied"})

    assert denied.status_code == 400
    assert (await _complete(member, flow_id, "late-code")).status_code == 422
    assert fake_provider.exchanged_codes == []


async def test_a_grant_with_fewer_scopes_than_requested_is_not_stored(
    connection_provider: IntegrationManifest, fake_provider: FakeProvider, browsers: dict[str, _Browser]
) -> None:
    fake_provider.granted_scope = "profile"
    member = browsers["member"]
    flow_id = await _start(member, connection_provider, ["docs.read"])

    completed = await _complete(member, flow_id, "narrow-code")

    assert completed.status_code == 422, completed.text
    assert await _rows(connection_provider.provider_id) == []


async def test_a_member_keeps_several_accounts_with_one_default(
    connection_provider: IntegrationManifest, fake_provider: FakeProvider, browsers: dict[str, _Browser]
) -> None:
    member = browsers["member"]
    first = await _connect(member, connection_provider, "first")
    fake_provider.account_id, fake_provider.account_email = "acct-2", "second@example.com"
    second = await _connect(member, connection_provider, "second")
    reconnected = await _connect(member, connection_provider, "second-again")

    assert first["is_default"] is True and second["is_default"] is False
    assert reconnected["id"] == second["id"]
    assert [row.is_default for row in await _rows(connection_provider.provider_id)] == [True, False]

    deleted = await member.client.delete(f"/connections/{first['id']}")

    assert deleted.status_code == 200, deleted.text
    [remaining] = await _rows(connection_provider.provider_id)
    assert str(remaining.id) == second["id"] and remaining.is_default is True


async def test_disconnect_deletes_the_secret_and_revokes_the_grant(
    connection_provider: IntegrationManifest, fake_provider: FakeProvider, browsers: dict[str, _Browser]
) -> None:
    member = browsers["member"]
    summary = await _connect(member, connection_provider, "code-revoke")
    async with (await get_database()).async_session_factory() as session:
        record = await get_connection(session, connection_id=summary["id"])
    assert record is not None
    refresh_token = decrypt_connection_secret(record).refresh_token

    not_owner = await browsers["other"].client.delete(f"/connections/{summary['id']}")
    deleted = await member.client.delete(f"/connections/{summary['id']}")

    assert not_owner.status_code == 404
    assert deleted.status_code == 200, deleted.text
    assert deleted.json() == {"connection_id": summary["id"], "revocation": "revoked"}
    assert fake_provider.revoked == [(refresh_token, "refresh_token")]
    assert await _rows(connection_provider.provider_id) == []


async def test_ciphertext_is_bound_to_its_row(
    connection_provider: IntegrationManifest, fake_provider: FakeProvider, browsers: dict[str, _Browser]
) -> None:
    """A ciphertext copied to another member's row, or read as another provider, fails authentication."""
    victim = await _connect(browsers["member"], connection_provider, "victim")
    fake_provider.account_id = "acct-attacker"
    attacker = await _connect(browsers["other"], connection_provider, "attacker")
    async with (await get_database()).async_session_factory() as session:
        await session.execute(
            sa.text(
                "UPDATE connections SET secret_ciphertext = (SELECT secret_ciphertext FROM connections WHERE id = "
                "CAST(:victim AS uuid)) WHERE id = CAST(:attacker AS uuid)"
            ),
            {"victim": victim["id"], "attacker": attacker["id"]},
        )
        await session.commit()
        moved = await get_connection(session, connection_id=attacker["id"])
        original = await get_connection(session, connection_id=victim["id"])
    assert moved is not None and original is not None

    with pytest.raises(ConnectionSecretDecryptionError):
        decrypt_connection_secret(moved)
    with pytest.raises(ConnectionSecretDecryptionError):
        decrypt_connection_secret(original.__class__(**{**_fields(original), "provider_id": "other_provider"}))
    set_current_tenant("another-tenant")
    try:
        with pytest.raises(ConnectionSecretDecryptionError):
            decrypt_connection_secret(original)
    finally:
        set_current_tenant(session_tenant())
    assert decrypt_connection_secret(original).access_token.startswith("access-")


def _fields(record: Any) -> dict[str, Any]:
    return {name: getattr(record, name) for name in record.__slots__}


async def _expire(connection_id: str) -> Any:
    async with (await get_database()).async_session_factory() as session:
        await session.execute(
            sa.text("UPDATE connections SET token_expires_at = :past WHERE id = CAST(:id AS uuid)"),
            {"past": utc_now_aware().replace(year=2020), "id": connection_id},
        )
        await session.commit()
        record = await get_connection(session, connection_id=connection_id)
    assert record is not None
    return record


async def test_refresh_rotates_the_refresh_token_once_under_concurrency(
    connection_provider: IntegrationManifest, fake_provider: FakeProvider, browsers: dict[str, _Browser]
) -> None:
    summary = await _connect(browsers["member"], connection_provider, "code-refresh")
    expired = await _expire(summary["id"])
    original_refresh = decrypt_connection_secret(expired).refresh_token

    results = await asyncio.gather(*(fresh_connection_secret(expired) for _ in range(4)))

    assert fake_provider.refresh_requests == [original_refresh]
    tokens = {secret.access_token for _record, secret in results}
    assert len(tokens) == 1
    refreshed, secret = results[0]
    assert refreshed.secret_version == expired.secret_version + 1
    assert secret.refresh_token != original_refresh
    assert secret.refresh_token in fake_provider.valid_refresh_tokens
    assert original_refresh not in fake_provider.valid_refresh_tokens

    again = await _expire(summary["id"])
    _record, next_secret = await fresh_connection_secret(again)
    assert fake_provider.refresh_requests == [original_refresh, secret.refresh_token]
    assert next_secret.access_token != secret.access_token


async def test_refresh_keeps_an_unrotated_refresh_token(
    connection_provider: IntegrationManifest, fake_provider: FakeProvider, browsers: dict[str, _Browser]
) -> None:
    fake_provider.rotate_refresh_tokens = False
    summary = await _connect(browsers["member"], connection_provider, "code-keep")
    expired = await _expire(summary["id"])
    original_refresh = decrypt_connection_secret(expired).refresh_token

    _record, secret = await fresh_connection_secret(expired)

    assert secret.refresh_token == original_refresh


async def test_invalid_grant_marks_the_connection_for_reconnect(
    connection_provider: IntegrationManifest, fake_provider: FakeProvider, browsers: dict[str, _Browser]
) -> None:
    summary = await _connect(browsers["member"], connection_provider, "code-dead")
    expired = await _expire(summary["id"])
    fake_provider.reject_refresh = "invalid_grant"

    with pytest.raises(ConnectionReauthRequiredError):
        await fresh_connection_secret(expired)

    [row] = await _rows(connection_provider.provider_id)
    assert row.status == "needs_reauth"
    listed = (await browsers["member"].client.get("/connections")).json()
    assert listed[0]["status"] == "needs_reauth"


async def test_a_transient_refresh_failure_leaves_the_connection_active(
    connection_provider: IntegrationManifest, fake_provider: FakeProvider, browsers: dict[str, _Browser]
) -> None:
    summary = await _connect(browsers["member"], connection_provider, "code-transient")
    expired = await _expire(summary["id"])
    fake_provider.reject_refresh = "temporarily_unavailable"

    with pytest.raises(oauth_broker.ConnectionRefreshError):
        await fresh_connection_secret(expired)

    [row] = await _rows(connection_provider.provider_id)
    assert row.status == "active"
