"""Unit tests for the single-flight MCP OAuth token refresh.

Covers the skew predicate, single-flight short-circuit, refresh-token rotation
(and preservation when omitted), invalid_grant -> needs_reauth, transient 5xx,
and the Redis-absent per-process fallback path.

Outbound HTTP is faked with ``httpx.MockTransport`` (respx is not a repo
dependency). ``McpService`` reads/writes are faked with an in-memory credential
store so no database is required.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
import json
from typing import Any
import uuid

import httpx
import pytest

from framework.context import tool_context
from framework.database import connection
from framework.mcp import token_refresh
from framework.mcp.credentials import (
    McpCredentialRecord,
    decrypt_mcp_credential_payload,
    encrypt_mcp_credential_payload,
)
from framework.mcp.models import McpServerRecord
from framework.mcp.service import McpService
from framework.mcp.token_refresh import (
    McpReauthRequiredError,
    McpTokenRefreshError,
    oauth_token_needs_refresh,
    refresh_oauth_credential,
)
from framework.utils.datetime_utils import utc_now_naive
from framework.utils.encryption import get_encryption_service

TOKEN_ENDPOINT = "https://auth.example.com/token"
ENDPOINT_URL = "https://mcpdemo.tools/mcp"


@pytest.mark.protected_behavior("security-0440")
@pytest.mark.parametrize(
    ("body", "expected_code"),
    [
        ({"error": "invalid_client", "error_description": "secret-refresh-token"}, "invalid_client"),
        ({"error": "invalid_request", "access_token": "secret-access-token"}, "invalid_request"),
        ({"error": "secret-refresh-token"}, "unrecognized"),
        ({"error": {"token": "secret-access-token"}}, "unrecognized"),
        ({"error": ["secret-access-token"]}, "unrecognized"),
        (["secret-access-token"], "unrecognized"),
        ({}, "unrecognized"),
        (b"<html>secret-refresh-token</html>", "unrecognized"),
    ],
)
async def test_refresh_rejection_exposes_only_allowlisted_provider_error(
    monkeypatch: pytest.MonkeyPatch, body: Any, expected_code: str
) -> None:
    server = _server()
    credential = _credential(server_id=server.id)
    store = _FakeStore()
    store.put(credential)
    store.install(monkeypatch)
    events: list[dict[str, Any]] = []
    monkeypatch.setattr(token_refresh.logger, "warning", lambda _message, **kwargs: events.append(kwargs))

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, content=body) if isinstance(body, bytes) else _token_response(body, status_code=400)

    async with _client_from_handler(handler) as http:
        with pytest.raises(McpTokenRefreshError) as caught:
            await refresh_oauth_credential(server=server, credential=credential, reason="test", http=http)

    assert str(caught.value) == f"OAuth token refresh failed: HTTP 400 (oauth_error={expected_code})"
    assert events == [
        {
            "event": "mcp.oauth.refresh_rejected",
            "data": {
                "server_id": server.id,
                "credential_scope": credential.credential_scope,
                "http_status": 400,
                "oauth_error": expected_code,
                "reason": "test",
            },
        }
    ]
    assert "secret-" not in str(events) + str(caught.value)
    assert store.needs_reauth_calls == []
    assert store.upserts == []


@pytest.fixture(autouse=True)
def _encryption_key(monkeypatch: pytest.MonkeyPatch) -> None:
    tenant_token = connection.set_current_tenant("mcp-refresh-test")
    execution = tool_context.current_tenant_id.set(None)
    principal = tool_context.current_auth_principal.set(None)
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    token_refresh._reset_local_locks_for_testing()
    yield
    get_encryption_service.cache_clear()
    token_refresh._reset_local_locks_for_testing()
    connection._current_tenant.reset(tenant_token)
    tool_context.current_tenant_id.reset(execution)
    tool_context.current_auth_principal.reset(principal)


@pytest.fixture(autouse=True)
def _no_redis(monkeypatch: pytest.MonkeyPatch) -> None:
    """Default every test to the per-process fallback lock (Redis absent)."""

    async def _none() -> None:
        return None

    monkeypatch.setattr(token_refresh, "_get_redis", _none)


@pytest.fixture(autouse=True)
def _passthrough_ssrf_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _guard(url: str) -> str:
        return url

    monkeypatch.setattr(token_refresh, "assert_url_fetch_allowed", _guard)


def _server(**overrides: Any) -> McpServerRecord:
    payload: dict[str, Any] = {
        "id": str(uuid.uuid4()),
        "name": "retail_demo",
        "display_name": "Retail Demo",
        "description": None,
        "icon": None,
        "endpoint_url": ENDPOINT_URL,
        "available": True,
        "allowed_credential_scopes": ("tenant", "user"),
        "default_credential_scope": "tenant",
    }
    payload.update(overrides)
    return McpServerRecord(**payload)


def _oauth_payload(
    *,
    access_token: str = "old-access",
    refresh_token: str | None = "old-refresh",
    expires_at: str | None = None,
) -> dict[str, Any]:
    tokens: dict[str, Any] = {"access_token": access_token, "token_type": "Bearer"}
    if refresh_token is not None:
        tokens["refresh_token"] = refresh_token
    if expires_at is not None:
        tokens["expires_at"] = expires_at
    return {
        "tokens": tokens,
        "client_info": {
            "client_id": "client-abc",
            "redirect_uris": ["https://app.example.com/cb"],
            "token_endpoint_auth_method": "none",
        },
        "authorization_server": "https://auth.example.com",
        "resource": ENDPOINT_URL,
        "token_endpoint": TOKEN_ENDPOINT,
        "grant_types_supported": ["authorization_code", "refresh_token"],
    }


def _credential(
    *,
    server_id: str,
    expires_in_seconds: int | None = -10,
    refreshable: bool = True,
    status: str = "active",
    payload: dict[str, Any] | None = None,
    credential_scope: str = "tenant",
    user_id: str | None = None,
) -> McpCredentialRecord:
    token_expires_at = None
    expires_at_iso = None
    if expires_in_seconds is not None:
        expiry = utc_now_naive() + timedelta(seconds=expires_in_seconds)
        token_expires_at = expiry
        expires_at_iso = expiry.replace(microsecond=0).isoformat() + "+00:00"
    payload = payload or _oauth_payload(expires_at=expires_at_iso)
    return McpCredentialRecord(
        id=str(uuid.uuid4()),
        server_id=server_id,
        credential_scope=credential_scope,  # type: ignore[arg-type]
        user_id=user_id,
        auth_type="oauth",
        encrypted_payload=encrypt_mcp_credential_payload(payload),
        status=status,  # type: ignore[arg-type]
        background_safe=credential_scope == "tenant",
        refreshable=refreshable,
        token_expires_at=token_expires_at,
        oauth_grant_id=str(uuid.uuid4()),
    )


class _FakeStore:
    """In-memory McpService stand-in keyed by (scope, user_id)."""

    def __init__(self) -> None:
        self.by_key: dict[tuple[str, str | None], McpCredentialRecord] = {}
        self.upserts: list[dict[str, Any]] = []
        self.needs_reauth_calls: list[str] = []

    def put(self, credential: McpCredentialRecord) -> None:
        self.by_key[(credential.credential_scope, credential.user_id)] = credential

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        store = self
        monkeypatch.setattr(token_refresh, "_perform_refresh", token_refresh._refresh_credential_after_lock)

        async def _get_runtime_credential(*, server_id, credential_scope, user_id, session=None):  # noqa: ANN001
            return store.by_key.get((credential_scope, user_id))

        async def _update_credential(**kwargs: Any) -> McpCredentialRecord | None:
            store.upserts.append(kwargs)
            current = next(
                (record for record in store.by_key.values() if record.id == kwargs["credential_id"]),
                None,
            )
            if (
                current is None
                or current.oauth_grant_id != kwargs["expected_oauth_grant_id"]
                or current.status != "active"
            ):
                return None
            expires_at = None
            tokens = kwargs["payload"]["tokens"]
            if "expires_at" in tokens:
                from framework.mcp.models import parse_oauth_expires_at

                expires_at = parse_oauth_expires_at(tokens["expires_at"]).replace(tzinfo=None)
            record = McpCredentialRecord(
                id=str(uuid.uuid4()),
                server_id=kwargs["server_id"],
                credential_scope=current.credential_scope,
                user_id=current.user_id,
                auth_type=kwargs["auth_type"],
                encrypted_payload=encrypt_mcp_credential_payload(kwargs["payload"]),
                status=kwargs["status"],
                background_safe=kwargs["background_safe"],
                refreshable=kwargs["refreshable"],
                token_expires_at=expires_at,
                oauth_grant_id=current.oauth_grant_id,
            )
            store.put(record)
            return record

        async def _set_credential_needs_reauth(  # noqa: ANN001
            *, server_id, credential_id, oauth_grant_id, session=None
        ):
            store.needs_reauth_calls.append(credential_id)
            marked = False
            for key, record in list(store.by_key.items()):
                if record.id == credential_id and record.oauth_grant_id == oauth_grant_id and record.status == "active":
                    marked = True
                    store.by_key[key] = McpCredentialRecord(
                        id=record.id,
                        server_id=record.server_id,
                        credential_scope=record.credential_scope,
                        user_id=record.user_id,
                        auth_type=record.auth_type,
                        encrypted_payload=record.encrypted_payload,
                        status="needs_reauth",
                        background_safe=record.background_safe,
                        refreshable=record.refreshable,
                        token_expires_at=record.token_expires_at,
                        oauth_grant_id=record.oauth_grant_id,
                    )
            return marked

        monkeypatch.setattr(McpService, "get_runtime_credential", _get_runtime_credential)
        monkeypatch.setattr(McpService, "update_credential", staticmethod(_update_credential))
        monkeypatch.setattr(
            McpService,
            "set_oauth_grant_needs_reauth",
            staticmethod(_set_credential_needs_reauth),
        )


def _client_from_handler(handler: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)


def _token_response(payload: dict[str, Any], status_code: int = 200) -> httpx.Response:
    return httpx.Response(status_code, content=json.dumps(payload).encode("utf-8"))


# --------------------------------------------------------------------------- #
# skew predicate
# --------------------------------------------------------------------------- #


@pytest.mark.protected_behavior("security-0433")
def test_oauth_token_needs_refresh_no_expiry_is_false() -> None:
    credential = _credential(server_id=str(uuid.uuid4()), expires_in_seconds=None)
    assert credential.token_expires_at is None
    assert oauth_token_needs_refresh(credential) is False


@pytest.mark.protected_behavior("security-0434")
def test_oauth_token_needs_refresh_within_skew_is_true() -> None:
    credential = _credential(server_id=str(uuid.uuid4()), expires_in_seconds=30)
    assert oauth_token_needs_refresh(credential, skew_seconds=60) is True


@pytest.mark.protected_behavior("security-0432")
def test_oauth_token_needs_refresh_beyond_skew_is_false() -> None:
    credential = _credential(server_id=str(uuid.uuid4()), expires_in_seconds=3600)
    assert oauth_token_needs_refresh(credential, skew_seconds=60) is False


@pytest.mark.protected_behavior("security-0431")
def test_oauth_token_needs_refresh_already_expired_is_true() -> None:
    credential = _credential(server_id=str(uuid.uuid4()), expires_in_seconds=-5)
    assert oauth_token_needs_refresh(credential) is True


# --------------------------------------------------------------------------- #
# refresh happy paths
# --------------------------------------------------------------------------- #


@pytest.mark.protected_behavior("security-0441")
@pytest.mark.parametrize("resource", [ENDPOINT_URL, "https://api.example.com"])
async def test_refresh_rotates_refresh_token_and_persists(monkeypatch: pytest.MonkeyPatch, resource: str) -> None:
    server = _server()
    store = _FakeStore()
    credential = _credential(server_id=server.id, payload={**_oauth_payload(), "resource": resource})
    store.put(credential)
    store.install(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == TOKEN_ENDPOINT
        body = dict(httpx.QueryParams(request.content.decode()))
        assert body["grant_type"] == "refresh_token"
        assert body["refresh_token"] == "old-refresh"
        assert body["resource"] == resource
        return _token_response(
            {
                "access_token": "new-access",
                "token_type": "Bearer",
                "refresh_token": "rotated-refresh",
                "expires_in": 3600,
            }
        )

    async with _client_from_handler(handler) as http:
        refreshed = await refresh_oauth_credential(server=server, credential=credential, reason="test", http=http)

    assert len(store.upserts) == 1
    payload = decrypt_mcp_credential_payload(refreshed.encrypted_payload)
    assert payload is not None
    assert payload["tokens"]["access_token"] == "new-access"
    assert payload["tokens"]["refresh_token"] == "rotated-refresh"
    assert payload["token_endpoint"] == TOKEN_ENDPOINT
    assert payload["resource"] == resource
    assert refreshed.status == "active"
    assert store.upserts[0]["expected_oauth_grant_id"] == credential.oauth_grant_id
    assert refreshed.oauth_grant_id == credential.oauth_grant_id


@pytest.mark.protected_behavior("security-0439")
async def test_refresh_preserves_old_refresh_token_when_omitted(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _server()
    store = _FakeStore()
    credential = _credential(server_id=server.id)
    store.put(credential)
    store.install(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        return _token_response({"access_token": "new-access", "token_type": "Bearer", "expires_in": 1800})

    async with _client_from_handler(handler) as http:
        refreshed = await refresh_oauth_credential(server=server, credential=credential, reason="test", http=http)

    payload = decrypt_mcp_credential_payload(refreshed.encrypted_payload)
    assert payload is not None
    # No refresh_token in the response -> the stored one is preserved (RFC 6749 §6).
    assert payload["tokens"]["refresh_token"] == "old-refresh"


@pytest.mark.protected_behavior("security-0438")
async def test_refresh_cannot_overwrite_a_concurrent_reconnect_grant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _server()
    store = _FakeStore()
    old_grant = _credential(server_id=server.id)
    new_grant = _credential(server_id=server.id, expires_in_seconds=3600)
    assert new_grant.oauth_grant_id != old_grant.oauth_grant_id
    store.put(old_grant)
    store.install(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        # Reauthorization commits grant B while grant A's provider refresh is in flight.
        store.put(new_grant)
        return _token_response({"access_token": "stale-refresh", "token_type": "Bearer", "expires_in": 1800})

    async with _client_from_handler(handler) as http:
        with pytest.raises(McpTokenRefreshError, match="credential changed"):
            await refresh_oauth_credential(server=server, credential=old_grant, reason="test", http=http)

    current = store.by_key[(new_grant.credential_scope, new_grant.user_id)]
    assert current.oauth_grant_id == new_grant.oauth_grant_id
    assert current.id == new_grant.id


@pytest.mark.protected_behavior("security-0444")
async def test_stale_invalid_grant_cannot_disable_a_concurrent_reconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _server()
    store = _FakeStore()
    old_grant = _credential(server_id=server.id)
    new_grant = _credential(server_id=server.id, expires_in_seconds=3600)
    store.put(old_grant)
    store.install(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        store.put(new_grant)
        return _token_response({"error": "invalid_grant"}, status_code=400)

    async with _client_from_handler(handler) as http:
        with pytest.raises(McpTokenRefreshError, match="credential changed"):
            await refresh_oauth_credential(server=server, credential=old_grant, reason="test", http=http)

    current = store.by_key[(new_grant.credential_scope, new_grant.user_id)]
    assert current.status == "active"
    assert current.oauth_grant_id == new_grant.oauth_grant_id


@pytest.mark.protected_behavior("security-0442")
async def test_refresh_short_circuits_when_reread_is_already_fresh(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _server()
    store = _FakeStore()
    expiring = _credential(server_id=server.id, expires_in_seconds=10)
    # The DB now holds a row whose token is fresh (another worker refreshed it).
    fresh = _credential(server_id=server.id, expires_in_seconds=3600)
    store.put(fresh)
    store.install(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - must not fire
        raise AssertionError("no token endpoint call when re-read row is fresh")

    async with _client_from_handler(handler) as http:
        result = await refresh_oauth_credential(server=server, credential=expiring, reason="test", http=http)

    assert store.upserts == []
    assert result.token_expires_at == fresh.token_expires_at


# --------------------------------------------------------------------------- #
# single-flight
# --------------------------------------------------------------------------- #


@pytest.mark.protected_behavior("security-0430")
@pytest.mark.parametrize("seconds,should_reauth", [(30, False), (-1, True)])
async def test_nonrefreshable_grant_expires_without_post_or_early_reauth(monkeypatch, seconds, should_reauth):
    server = _server()
    credential = _credential(server_id=server.id, expires_in_seconds=seconds, refreshable=False)
    store = _FakeStore()
    store.put(credential)
    store.install(monkeypatch)

    def handler(_request):
        raise AssertionError("Nonrefreshable grants must not call token or metadata endpoints")

    async with _client_from_handler(handler) as http:
        if should_reauth:
            with pytest.raises(McpReauthRequiredError):
                await refresh_oauth_credential(server=server, credential=credential, reason="test", http=http)
            assert store.needs_reauth_calls == [credential.id]
        else:
            assert (
                await refresh_oauth_credential(server=server, credential=credential, reason="test", http=http)
                == credential
            )
            assert store.needs_reauth_calls == []


@pytest.mark.protected_behavior("security-0429")
@pytest.mark.parametrize(
    "grants", [["authorization_code"], ["authorization_code", "refresh_token"], None, "unavailable"]
)
async def test_legacy_grant_resolves_metadata_once_before_refresh(monkeypatch, grants):
    server = _server()
    payload = _oauth_payload(expires_at=(utc_now_naive() - timedelta(seconds=10)).isoformat() + "+00:00")
    payload.pop("grant_types_supported")
    credential = _credential(server_id=server.id, payload=payload)
    store = _FakeStore()
    store.put(credential)
    store.install(monkeypatch)
    from framework.mcp import oauth_flow

    async def guard(url):
        return url

    monkeypatch.setattr(oauth_flow, "assert_url_fetch_allowed", guard)
    calls = []

    def handler(request):
        calls.append(request.method)
        if request.method == "GET":
            if grants == "unavailable":
                return httpx.Response(503)
            metadata = {
                "issuer": "https://auth.example.com",
                "authorization_endpoint": "https://auth.example.com/authorize",
                "token_endpoint": TOKEN_ENDPOINT,
                "response_types_supported": ["code"],
            }
            if grants is not None:
                metadata["grant_types_supported"] = grants
            return _token_response(metadata)
        return _token_response({"access_token": "new", "token_type": "Bearer", "expires_in": 3600})

    async with _client_from_handler(handler) as http:
        if grants == ["authorization_code"]:
            with pytest.raises(McpReauthRequiredError):
                await refresh_oauth_credential(server=server, credential=credential, reason="test", http=http)
            assert calls == ["GET"]
        else:
            result = await refresh_oauth_credential(server=server, credential=credential, reason="test", http=http)
            await refresh_oauth_credential(server=server, credential=result, reason="test", http=http)
            assert calls[-1] == "POST"
            assert calls.count("POST") == 1
            if grants != "unavailable":
                assert calls == ["GET", "POST"]
    persisted = store.by_key[(credential.credential_scope, credential.user_id)]
    if grants == "unavailable":
        assert "grant_types_supported" not in persisted.plaintext_payload()
    else:
        assert persisted.plaintext_payload()["grant_types_supported"] == grants


@pytest.mark.protected_behavior("security-0427")
async def test_distributed_refresh_waiter_accepts_unexpired_nonrefreshable_grant(monkeypatch):
    server = _server()
    credential = _credential(server_id=server.id, refreshable=False, expires_in_seconds=30)
    store = _FakeStore()
    store.put(credential)
    store.install(monkeypatch)

    async def no_wait(_seconds):
        raise AssertionError("A valid nonrefreshable grant must not wait for impossible refresh")

    monkeypatch.setattr(token_refresh.asyncio, "sleep", no_wait)
    assert await token_refresh._await_other_refresh(server=server, credential=credential, session=None) == credential


@pytest.mark.protected_behavior("security-0443")
async def test_single_flight_second_caller_skips_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _server()
    store = _FakeStore()
    credential = _credential(server_id=server.id, expires_in_seconds=10)
    store.put(credential)
    store.install(monkeypatch)
    call_count = 0
    gate = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        # Hold the first refresh open until both callers are inside the lock path.
        await gate.wait()
        return _token_response(
            {"access_token": "new-access", "token_type": "Bearer", "refresh_token": "r2", "expires_in": 3600}
        )

    async def _run(http: httpx.AsyncClient) -> McpCredentialRecord:
        return await refresh_oauth_credential(server=server, credential=credential, reason="test", http=http)

    async with _client_from_handler(handler) as http:
        first = asyncio.create_task(_run(http))
        await asyncio.sleep(0.05)  # let the first acquire the per-process lock
        second = asyncio.create_task(_run(http))
        await asyncio.sleep(0.05)
        gate.set()
        results = await asyncio.gather(first, second)

    # Exactly one real token-endpoint call; the second caller waited on the lock
    # and then short-circuited on the now-fresh re-read.
    assert call_count == 1
    assert len(store.upserts) == 1
    for result in results:
        payload = decrypt_mcp_credential_payload(result.encrypted_payload)
        assert payload is not None
        assert payload["tokens"]["access_token"] == "new-access"


# --------------------------------------------------------------------------- #
# error mapping
# --------------------------------------------------------------------------- #


@pytest.mark.protected_behavior("security-0428")
async def test_invalid_grant_marks_needs_reauth_and_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _server()
    store = _FakeStore()
    credential = _credential(server_id=server.id)
    store.put(credential)
    store.install(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        return _token_response({"error": "invalid_grant"}, status_code=400)

    async with _client_from_handler(handler) as http:
        with pytest.raises(McpReauthRequiredError) as exc_info:
            await refresh_oauth_credential(server=server, credential=credential, reason="test", http=http)

    assert exc_info.value.credential_scope == "tenant"
    assert "a tenant admin must re-authorize" in str(exc_info.value)
    assert store.needs_reauth_calls == [credential.id]
    assert store.upserts == []


@pytest.mark.protected_behavior("security-0426")
async def test_401_from_token_endpoint_marks_needs_reauth(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _server()
    store = _FakeStore()
    credential = _credential(server_id=server.id, credential_scope="user", user_id="auth0|u1")
    store.put(credential)
    store.install(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        return _token_response({"error": "invalid_client"}, status_code=401)

    async with _client_from_handler(handler) as http:
        with pytest.raises(McpReauthRequiredError) as exc_info:
            await refresh_oauth_credential(server=server, credential=credential, reason="test", http=http)

    assert exc_info.value.credential_scope == "user"
    assert "re-authorize" in str(exc_info.value)
    assert store.needs_reauth_calls == [credential.id]


@pytest.mark.protected_behavior("security-0445")
async def test_transient_5xx_raises_without_status_change(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _server()
    store = _FakeStore()
    credential = _credential(server_id=server.id)
    store.put(credential)
    store.install(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        return _token_response({"error": "temporarily_unavailable"}, status_code=503)

    async with _client_from_handler(handler) as http:
        with pytest.raises(McpTokenRefreshError, match="HTTP 503"):
            await refresh_oauth_credential(server=server, credential=credential, reason="test", http=http)

    assert store.needs_reauth_calls == []
    assert store.upserts == []
    # Status is untouched in the store.
    assert store.by_key[("tenant", None)].status == "active"


# --------------------------------------------------------------------------- #
# Redis fallback
# --------------------------------------------------------------------------- #


@pytest.mark.protected_behavior("security-0435")
async def test_redis_absent_uses_per_process_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    # _no_redis autouse already forces get_shared_redis -> None; assert the
    # refresh still completes through the per-process fallback lock.
    server = _server()
    store = _FakeStore()
    credential = _credential(server_id=server.id)
    store.put(credential)
    store.install(monkeypatch)
    bound_key = token_refresh._refresh_lock_key(credential)
    tenant_token = connection.set_current_tenant(None)
    try:
        from config.settings import settings

        monkeypatch.setattr(settings, "AGENTFLOW_TENANT_ROUTING_MODE", "configured")
        monkeypatch.setenv("TENANT", "standalone-mcp")
        standalone_key = token_refresh._refresh_lock_key(credential)
        assert standalone_key != bound_key
        assert standalone_key == f"agentflow_mcp_token_refresh:standalone-mcp:{credential.id}"
    finally:
        connection._current_tenant.reset(tenant_token)

    def handler(request: httpx.Request) -> httpx.Response:
        return _token_response(
            {"access_token": "new-access", "token_type": "Bearer", "refresh_token": "r2", "expires_in": 3600}
        )

    async with _client_from_handler(handler) as http:
        refreshed = await refresh_oauth_credential(server=server, credential=credential, reason="test", http=http)

    payload = decrypt_mcp_credential_payload(refreshed.encrypted_payload)
    assert payload is not None
    assert payload["tokens"]["access_token"] == "new-access"
    # Idle locks must not retain tenant identities or their event loops.
    assert dict(token_refresh._local_locks) == {}


class _FakeRedis:
    """Minimal SET NX PX + compare-and-delete-Lua Redis stand-in."""

    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    async def set(self, key: str, value: str, *, px: int, nx: bool) -> bool:
        if nx and key in self.store:
            return False
        self.store[key] = value
        return True

    async def eval(self, _script: str, _numkeys: int, key: str, token: str) -> int:
        if self.store.get(key) == token:
            del self.store[key]
            return 1
        return 0


@pytest.mark.protected_behavior("security-0437")
async def test_redis_lock_held_short_circuits_to_other_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _server()
    store = _FakeStore()
    expiring = _credential(server_id=server.id, expires_in_seconds=10)
    # Simulate another holder having already refreshed: the DB row is fresh, and
    # the Redis key is already taken so our caller cannot acquire the lock.
    fresh = _credential(server_id=server.id, expires_in_seconds=3600)
    store.put(fresh)
    store.install(monkeypatch)

    fake_redis = _FakeRedis()
    fake_redis.store[token_refresh._refresh_lock_key(expiring)] = "other-holder"

    async def _redis() -> _FakeRedis:
        return fake_redis

    monkeypatch.setattr(token_refresh, "_get_redis", _redis)

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - must not fire
        raise AssertionError("second caller must not POST the token endpoint")

    async with _client_from_handler(handler) as http:
        result = await refresh_oauth_credential(server=server, credential=expiring, reason="test", http=http)

    assert store.upserts == []
    assert result.token_expires_at == fresh.token_expires_at


@pytest.mark.protected_behavior("security-0436")
async def test_redis_lock_acquired_releases_after_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _server()
    store = _FakeStore()
    credential = _credential(server_id=server.id)
    store.put(credential)
    store.install(monkeypatch)

    fake_redis = _FakeRedis()

    async def _redis() -> _FakeRedis:
        return fake_redis

    monkeypatch.setattr(token_refresh, "_get_redis", _redis)

    def handler(request: httpx.Request) -> httpx.Response:
        return _token_response(
            {"access_token": "new-access", "token_type": "Bearer", "refresh_token": "r2", "expires_in": 3600}
        )

    async with _client_from_handler(handler) as http:
        await refresh_oauth_credential(server=server, credential=credential, reason="test", http=http)

    # Lock was released (compare-and-delete) so the next refresh can acquire it.
    assert fake_redis.store == {}
    assert len(store.upserts) == 1
