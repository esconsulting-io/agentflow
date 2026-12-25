"""Unit tests for the interactive MCP OAuth authorization flow.

Covers discovery (RFC 9728 + RFC 8414), client resolution (pre-registered and
dynamic registration), the PKCE start, and the token exchange — including
consume-once, expiry, redirect/initiator mismatch, and redacted error mapping.

Outbound HTTP is faked with ``httpx.MockTransport`` (respx is not a repo
dependency). DB state is faked with an in-memory session that implements only
the SQLAlchemy operations the flow uses.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
import json
from types import SimpleNamespace
from typing import Any
import uuid

import httpx
from mcp.shared.auth import OAuthClientInformationFull
import pytest

from agentflow_core.credential_binding import secret_associated_data
from agentflow_core.mcp import oauth_flow
from agentflow_core.mcp.credentials import (
    McpCredentialRecord,
    decrypt_mcp_credential_payload,
    encrypt_mcp_credential_payload,
)
from agentflow_core.mcp.oauth_flow import (
    McpOauthFlowError,
    build_direct_callback_state,
    discover_authorization_server,
    exchange_authorization_pending_completion,
    peek_oauth_state,
    resolve_client,
    start_authorization,
    tenant_from_direct_callback_state,
    validate_redirect_uri,
)
from agentflow_core.mcp.service import McpService
from agentflow_core.mcp_contract import McpServerRecord
from agentflow_core.oauth.flow_states import state_hash
from agentflow_core.oauth.protocol import apply_client_authentication
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.utils.encryption import get_encryption_service
from tests.fixtures.mcp_secret_tenant import mcp_secret_tenant  # noqa: F401

REDIRECT_URI = "https://app.example.com/mcp/oauth/callback"
ALLOWED_ORIGINS = "https://app.example.com"
ENDPOINT_URL = "https://mcpdemo.tools/mcp"
AUTH_ISSUER = "https://auth.example.com"


@pytest.fixture(autouse=True)
def encryption_key(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Pin ENCRYPTION_KEY so state/credential payload encryption is hermetic.

    CI runs without a .env; the flow encrypts state payloads on every start and
    credential payloads on every exchange. The cached service is cleared on
    both sides so neither a previously cached instance nor this key leaks
    across test files.
    """
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    yield
    get_encryption_service.cache_clear()


@pytest.fixture(autouse=True)
def passthrough_ssrf_guard(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Replace the SSRF guard with a pass-through that records every checked URL.

    The real ``assert_url_fetch_allowed`` does live DNS resolution, which is not
    available offline. Tests assert the guard is invoked on every outbound URL;
    the guard's own resolution behavior is covered by url_safety tests. Tests
    that exercise a *blocking* guard re-patch it locally (which wins because the
    test body runs after this autouse fixture).
    """
    seen: list[str] = []

    async def _guard(url: str) -> str:
        seen.append(url)
        return url

    monkeypatch.setattr(oauth_flow, "assert_url_fetch_allowed", _guard)
    return seen


def _server(**overrides: Any) -> McpServerRecord:
    payload: dict[str, Any] = {
        "id": str(uuid.uuid4()),
        "name": "retail_demo",
        "display_name": "Retail Demo",
        "description": None,
        "icon": None,
        "endpoint_url": ENDPOINT_URL,
        "available": True,
        "auth_type": "oauth",
        "tenant_context_header": None,
        "oauth_issuer": None,
        "oauth_client_id": None,
        "oauth_scopes": None,
        "has_oauth_client_secret": False,
        "last_catalog": None,
        "catalog_digest": None,
        "last_discovered_at": None,
    }
    payload.update(overrides)
    return McpServerRecord(**payload)


def _as_metadata(**overrides: Any) -> dict[str, Any]:
    metadata = {
        "issuer": AUTH_ISSUER,
        "authorization_endpoint": f"{AUTH_ISSUER}/authorize",
        "token_endpoint": f"{AUTH_ISSUER}/token",
    }
    metadata.update(overrides)
    return metadata


# --------------------------------------------------------------------------- #
# Fake DB session
# --------------------------------------------------------------------------- #


class _FakeResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalar_one_or_none(self) -> Any:
        if not self._rows:
            return None
        if len(self._rows) > 1:  # pragma: no cover - defensive
            raise AssertionError("expected at most one row")
        return self._rows[0]

    def first(self) -> Any:
        return self.fetchone()

    def fetchone(self) -> Any:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[Any]:
        return list(self._rows)

    @property
    def rowcount(self) -> int:
        return len(self._rows)


class _FakeState:
    """Mutable stand-in for an ``oauth_flow_states`` row of kind ``mcp_server``."""

    def __init__(self, **kwargs: Any) -> None:
        self.state = kwargs["state"]
        self.server_id = kwargs["server_id"]
        self.credential_scope = kwargs["credential_scope"]
        self.user_id = kwargs.get("user_id")
        self.redirect_uri = kwargs["redirect_uri"]
        self.encrypted_payload = kwargs["encrypted_payload"]
        self.expires_at = kwargs["expires_at"]
        self.consumed_at = kwargs.get("consumed_at")
        self.created_at = kwargs.get("created_at")
        self.server = kwargs.get("server")
        self.flow_status = kwargs.get("flow_status", "pending")
        self.credential_grant_id = kwargs.get("credential_grant_id")
        self.flow_kind = "mcp_server"
        self._state_hash = kwargs.get("state_hash")

    @property
    def state_hash(self) -> str:
        return self._state_hash or state_hash(self.state)

    @property
    def payload(self) -> Any:
        return self.encrypted_payload

    @payload.setter
    def payload(self, value: Any) -> None:
        self.encrypted_payload = value


class _FakeSession:
    """Minimal async session supporting the OAuth-flow DB operations.

    Recognizes select/delete against ``oauth_flow_states`` and routes credential
    inserts through a captured ``upsert_credential`` rather than SQL.
    """

    def __init__(self, store: dict[str, _FakeState]) -> None:
        self.store = store
        self.committed = 0

    async def execute(self, statement: Any, params: Any | None = None) -> _FakeResult:
        from sqlalchemy.sql.dml import Delete
        from sqlalchemy.sql.elements import TextClause
        from sqlalchemy.sql.selectable import Select

        if isinstance(statement, TextClause) and "FROM mcp_servers" in str(statement):
            server = next(
                (row.server for row in self.store.values() if row.server is not None and row.server.id == params["id"]),
                None,
            )
            fields = (
                "auth_type",
                "available",
                "endpoint_url",
                "oauth_resource",
                "oauth_issuer",
                "oauth_client_id",
                "oauth_scopes",
            )
            return _FakeResult(
                [
                    SimpleNamespace(
                        **{field: getattr(server, field) for field in fields}, oauth_client_secret_encrypted=None
                    )
                ]
                if server is not None
                else []
            )
        if isinstance(statement, TextClause) and str(statement).startswith("UPDATE integration_action_requests"):
            return _FakeResult([])
        if isinstance(statement, Select):
            # Filter by state == :value if a where clause references state.
            state_value = _extract_state_filter(statement)
            if state_value is not None:
                row = next((row for row in self.store.values() if row.state_hash == state_value), None)
                return _FakeResult([row] if row is not None else [])
            return _FakeResult(list(self.store.values()))
        if isinstance(statement, Delete):
            now = utc_now_aware()
            expired = [key for key, row in self.store.items() if row.expires_at < now]
            for key in expired:
                del self.store[key]
            return _FakeResult([])
        raise AssertionError(f"unexpected statement: {statement!r}")

    def add(self, obj: Any) -> None:
        # The flow only adds OAuthFlowState ORM instances; copy into a _FakeState keyed by the state hash.
        row = _FakeState(
            state=obj.state_hash,
            state_hash=obj.state_hash,
            server_id=obj.server_id,
            credential_scope="user" if obj.user_id is not None else "tenant",
            user_id=obj.user_id,
            redirect_uri=obj.redirect_uri,
            encrypted_payload=obj.payload,
            expires_at=obj.expires_at,
            consumed_at=obj.consumed_at,
            created_at=obj.created_at,
        )
        self.store[obj.state_hash] = row

    async def commit(self) -> None:
        self.committed += 1

    async def rollback(self) -> None:  # pragma: no cover - unique collision path
        pass


def _extract_state_filter(statement: Any) -> str | None:
    """Best-effort extraction of the ``state == <value>`` literal from a select."""
    try:
        whereclause = statement.whereclause
    except AttributeError:  # pragma: no cover
        return None
    if whereclause is None:
        return None
    for criterion in _iter_binary(whereclause):
        right = getattr(criterion, "right", None)
        value = getattr(right, "value", None)
        if isinstance(value, str) and len(value) == 64:
            return value
    return None


def _iter_binary(clause: Any) -> list[Any]:
    clauses = getattr(clause, "clauses", None)
    if clauses is not None:
        result: list[Any] = []
        for child in clauses:
            result.extend(_iter_binary(child))
        return result
    return [clause]


# --------------------------------------------------------------------------- #
# HTTP transport helpers
# --------------------------------------------------------------------------- #


def _json_response(payload: dict[str, Any], status_code: int = 200) -> httpx.Response:
    return httpx.Response(status_code, content=json.dumps(payload).encode("utf-8"))


def _client_from_handler(handler: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)


# --------------------------------------------------------------------------- #
# redirect-uri validation
# --------------------------------------------------------------------------- #


@pytest.mark.protected_behavior("security-0340")
def test_validate_redirect_uri_requires_configured_allowlist() -> None:
    with pytest.raises(McpOauthFlowError, match="not configured"):
        validate_redirect_uri(REDIRECT_URI, allowed_origins_raw="")


@pytest.mark.protected_behavior("security-0338")
def test_validate_redirect_uri_rejects_origin_not_in_allowlist() -> None:
    with pytest.raises(McpOauthFlowError, match="not in the configured allowlist"):
        validate_redirect_uri("https://evil.example.com/cb", allowed_origins_raw=ALLOWED_ORIGINS)


@pytest.mark.protected_behavior("security-0337")
def test_validate_redirect_uri_rejects_non_localhost_http() -> None:
    with pytest.raises(McpOauthFlowError, match="https"):
        validate_redirect_uri("http://app.example.com/cb", allowed_origins_raw="http://app.example.com")


@pytest.mark.protected_behavior("security-0336")
def test_validate_redirect_uri_allows_localhost_http() -> None:
    result = validate_redirect_uri("http://localhost:5173/cb", allowed_origins_raw="http://localhost:5173")
    assert result == "http://localhost:5173/cb"


@pytest.mark.protected_behavior("security-0334")
def test_validate_redirect_uri_accepts_https_member() -> None:
    assert validate_redirect_uri(REDIRECT_URI, allowed_origins_raw=ALLOWED_ORIGINS) == REDIRECT_URI


@pytest.mark.protected_behavior("security-0335")
def test_validate_redirect_uri_accepts_single_label_https_wildcard() -> None:
    redirect_uri = "https://piedpiper.apps.example.com/settings/integrations/mcp/callback"

    assert validate_redirect_uri(redirect_uri, allowed_origins_raw="https://*.apps.example.com") == redirect_uri


@pytest.mark.protected_behavior("security-0312")
def test_direct_callback_state_round_trips_verified_tenant() -> None:
    state = build_direct_callback_state(tenant_id="agentflow")

    assert tenant_from_direct_callback_state(state) == "agentflow"


@pytest.mark.protected_behavior("security-0311")
def test_direct_callback_state_rejects_tampering() -> None:
    state = build_direct_callback_state(tenant_id="agentflow")
    tenant, nonce, signature = state.split(".")

    assert tenant_from_direct_callback_state(f"other.{nonce}.{signature}") is None


@pytest.mark.protected_behavior("security-0339")
@pytest.mark.parametrize(
    "redirect_uri",
    [
        "https://apps.example.com/callback",
        "https://nested.piedpiper.apps.example.com/callback",
        "https://piedpiper.apps.example.com.evil.example/callback",
        "https://piedpiper.apps.example.com:8443/callback",
        "https://piedpiper.apps.example.com:invalid/callback",
        "https://user@piedpiper.apps.example.com/callback",
    ],
)
def test_validate_redirect_uri_rejects_origins_outside_single_label_https_wildcard(redirect_uri: str) -> None:
    with pytest.raises(McpOauthFlowError, match="not in the configured allowlist"):
        validate_redirect_uri(redirect_uri, allowed_origins_raw="https://*.apps.example.com")


# --------------------------------------------------------------------------- #
# discovery
# --------------------------------------------------------------------------- #


@pytest.mark.protected_behavior("security-0317")
async def test_discovery_uses_oauth_issuer_override() -> None:
    server = _server(oauth_issuer=AUTH_ISSUER, oauth_client_id="client-123")
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.path.startswith("/.well-known/oauth-authorization-server"):
            return _json_response(_as_metadata())
        return httpx.Response(404)

    async with _client_from_handler(handler) as client:
        discovered = await discover_authorization_server(server, client=client)

    assert discovered.authorization_endpoint == f"{AUTH_ISSUER}/authorize"
    assert discovered.token_endpoint == f"{AUTH_ISSUER}/token"
    # No MCP-endpoint probe happens when oauth_issuer is set.
    assert all("mcpdemo.tools" not in url for url in seen)


@pytest.mark.protected_behavior("security-0318")
async def test_discovery_via_www_authenticate_resource_metadata() -> None:
    server = _server()

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == ENDPOINT_URL:
            return httpx.Response(
                401,
                headers={
                    "WWW-Authenticate": (
                        'Bearer resource_metadata="https://mcpdemo.tools/.well-known/oauth-protected-resource/mcp"'
                    )
                },
            )
        if request.url.path == "/.well-known/oauth-protected-resource/mcp":
            return _json_response(
                {
                    "resource": ENDPOINT_URL,
                    "authorization_servers": [AUTH_ISSUER],
                }
            )
        if request.url.path.startswith("/.well-known/oauth-authorization-server"):
            return _json_response(_as_metadata(registration_endpoint=f"{AUTH_ISSUER}/register"))
        return httpx.Response(404)

    async with _client_from_handler(handler) as client:
        discovered = await discover_authorization_server(server, client=client)

    # authorization_server is the AS metadata issuer (pydantic AnyHttpUrl normalizes).
    assert discovered.authorization_server.rstrip("/") == AUTH_ISSUER
    assert discovered.registration_endpoint == f"{AUTH_ISSUER}/register"


@pytest.mark.protected_behavior("security-0315")
async def test_discovery_falls_back_to_well_known_resource_metadata() -> None:
    server = _server()

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == ENDPOINT_URL:
            # No WWW-Authenticate header -> client must try well-known paths.
            return httpx.Response(401)
        if request.url.path == "/.well-known/oauth-protected-resource/mcp":
            return _json_response({"resource": ENDPOINT_URL, "authorization_servers": [AUTH_ISSUER]})
        if request.url.path.startswith("/.well-known/oauth-authorization-server"):
            return _json_response(_as_metadata())
        return httpx.Response(404)

    async with _client_from_handler(handler) as client:
        discovered = await discover_authorization_server(server, client=client)

    assert discovered.token_endpoint == f"{AUTH_ISSUER}/token"


@pytest.mark.protected_behavior("security-0314")
async def test_discovery_errors_when_no_authorization_server_advertised() -> None:
    server = _server()

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == ENDPOINT_URL:
            return httpx.Response(401)
        return httpx.Response(404)

    async with _client_from_handler(handler) as client:
        with pytest.raises(McpOauthFlowError, match="authorization server"):
            await discover_authorization_server(server, client=client)


@pytest.mark.protected_behavior("security-0313")
async def test_discovery_errors_when_metadata_missing_endpoints() -> None:
    server = _server(oauth_issuer=AUTH_ISSUER, oauth_client_id="client-123")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/.well-known/oauth-authorization-server"):
            # Missing token_endpoint -> OAuthMetadata parse fails -> None.
            return _json_response({"issuer": AUTH_ISSUER, "authorization_endpoint": f"{AUTH_ISSUER}/authorize"})
        return httpx.Response(404)

    async with _client_from_handler(handler) as client:
        with pytest.raises(McpOauthFlowError, match="metadata"):
            await discover_authorization_server(server, client=client)


@pytest.mark.protected_behavior("security-0316")
async def test_discovery_ssrf_guard_blocks_private_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _server(oauth_issuer="https://internal.local", oauth_client_id="client-123")
    calls: list[str] = []

    async def _blocking_guard(url: str) -> str:
        calls.append(url)
        from agentflow_core.security.url_safety import UnsafeUrlError

        raise UnsafeUrlError("URL host resolves to a non-public address")

    monkeypatch.setattr(oauth_flow, "assert_url_fetch_allowed", _blocking_guard)

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - never reached
        raise AssertionError("SSRF guard must block before any fetch")

    async with _client_from_handler(handler) as client:
        with pytest.raises(McpOauthFlowError, match="not an allowed URL"):
            await discover_authorization_server(server, client=client)
    assert calls  # guard was invoked


# --------------------------------------------------------------------------- #
# client resolution
# --------------------------------------------------------------------------- #


def _discovered(**overrides: Any) -> oauth_flow._DiscoveredAuthorizationServer:
    payload: dict[str, Any] = {
        "authorization_server": AUTH_ISSUER,
        "authorization_endpoint": f"{AUTH_ISSUER}/authorize",
        "token_endpoint": f"{AUTH_ISSUER}/token",
        "registration_endpoint": None,
        "token_endpoint_auth_methods_supported": (),
        "scopes_supported": (),
    }
    payload.update(overrides)
    return oauth_flow._DiscoveredAuthorizationServer(**payload)


@pytest.mark.protected_behavior("security-0331")
async def test_resolve_client_prefers_pre_registered(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _server(oauth_issuer=AUTH_ISSUER, oauth_client_id="client-abc", has_oauth_client_secret=True)

    async def _secret(_server_id: str) -> str:
        return "s3cret"

    monkeypatch.setattr(McpService, "get_server_oauth_client_secret", staticmethod(_secret))

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - no DCR
        raise AssertionError("pre-registered client must not call registration")

    async with _client_from_handler(handler) as client:
        resolved = await resolve_client(
            server=server,
            discovered=_discovered(token_endpoint_auth_methods_supported=("client_secret_basic",)),
            redirect_uri=REDIRECT_URI,
            client=client,
        )

    assert resolved.client_info.client_id == "client-abc"
    assert resolved.client_info.client_secret == "s3cret"
    assert resolved.client_info.token_endpoint_auth_method == "client_secret_basic"


@pytest.mark.protected_behavior("security-0329")
@pytest.mark.parametrize(
    "grants,requested",
    [(None, ["authorization_code", "refresh_token"]), (("authorization_code",), ["authorization_code"])],
)
async def test_resolve_client_dynamic_registration(grants, requested) -> None:
    # DCR servers carry no pre-registered client config (oauth_scopes requires an
    # issuer per the server contract, so scope flows from AS metadata instead).
    server = _server()

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == f"{AUTH_ISSUER}/register"
        body = json.loads(request.content)
        assert body["client_name"] == "AgentFlow"
        assert body["grant_types"] == requested
        assert body["redirect_uris"] == [REDIRECT_URI]
        return _json_response(
            {
                "client_id": "dyn-1",
                "redirect_uris": [REDIRECT_URI],
                "grant_types": ["authorization_code", "refresh_token"],
                "token_endpoint_auth_method": "client_secret_post",
                "client_secret": "dyn-secret",
            },
            status_code=201,
        )

    async with _client_from_handler(handler) as client:
        resolved = await resolve_client(
            server=server,
            discovered=_discovered(registration_endpoint=f"{AUTH_ISSUER}/register", grant_types_supported=grants),
            redirect_uri=REDIRECT_URI,
            client=client,
        )

    assert resolved.client_info.client_id == "dyn-1"


@pytest.mark.protected_behavior("security-0330")
async def test_resolve_client_errors_without_client_or_registration() -> None:
    server = _server()

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("no HTTP expected")

    async with _client_from_handler(handler) as client:
        with pytest.raises(McpOauthFlowError, match="pre-registered OAuth client"):
            await resolve_client(
                server=server,
                discovered=_discovered(registration_endpoint=None),
                redirect_uri=REDIRECT_URI,
                client=client,
            )


# --------------------------------------------------------------------------- #
# start
# --------------------------------------------------------------------------- #


@pytest.mark.protected_behavior("security-0332")
@pytest.mark.parametrize("configured_resource", [None, "https://api.example.com"])
async def test_start_authorization_persists_state_and_builds_url(configured_resource: str | None) -> None:
    server = _server(
        oauth_issuer=AUTH_ISSUER,
        oauth_client_id="client-abc",
        oauth_scopes="read write",
        oauth_resource=configured_resource,
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/.well-known/oauth-authorization-server"):
            return _json_response(_as_metadata())
        return httpx.Response(404)

    store: dict[str, _FakeState] = {}
    session = _FakeSession(store)
    async with _client_from_handler(handler) as client:
        result = await start_authorization(
            server=server,
            credential_scope="user",
            user_id="auth0|owner",
            redirect_uri=REDIRECT_URI,
            completion_url="https://app.example.com/mcp/oauth/complete",
            client=client,
            session=session,
        )

    assert state_hash(result.state) in store
    row = store[state_hash(result.state)]
    assert row.credential_scope == "user"
    assert row.user_id == "auth0|owner"
    assert row.redirect_uri == REDIRECT_URI
    assert row.expires_at > utc_now_aware()
    assert row.expires_at <= utc_now_aware() + timedelta(seconds=oauth_flow.OAUTH_STATE_TTL_SECONDS + 5)

    # Encrypted payload round-trips to the PKCE verifier + client info.
    decrypted = decrypt_mcp_credential_payload(
        row.encrypted_payload,
        associated_data=secret_associated_data("mcp_flow", row.state_hash, str(row.server_id), row.user_id),
    )
    assert decrypted is not None
    assert decrypted["token_endpoint"] == f"{AUTH_ISSUER}/token"
    assert isinstance(decrypted["code_verifier"], str) and decrypted["code_verifier"]

    assert result.authorization_url.startswith(f"{AUTH_ISSUER}/authorize?")
    assert "code_challenge=" in result.authorization_url
    assert "code_challenge_method=S256" in result.authorization_url
    assert f"state={result.state}" in result.authorization_url
    expected_resource = configured_resource or ENDPOINT_URL
    assert httpx.URL(result.authorization_url).params["resource"] == expected_resource
    assert decrypted["resource"] == expected_resource
    assert "scope=read+write" in result.authorization_url


@pytest.mark.protected_behavior("security-0326")
def test_oauth_state_signing_derives_a_domain_separated_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MCP_OAUTH_STATE_SIGNING_SECRET", raising=False)
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)

    agentflow_key = oauth_flow._oauth_state_signing_key(tenant="agentflow")
    other_key = oauth_flow._oauth_state_signing_key(tenant="other")

    assert agentflow_key != ("0" * 64).encode()
    assert agentflow_key != other_key


@pytest.mark.protected_behavior("security-0333")
async def test_start_authorization_rejects_tenant_owned_oauth_before_discovery() -> None:
    with pytest.raises(McpOauthFlowError, match="bound to a user principal"):
        await start_authorization(
            server=_server(),
            credential_scope="tenant",
            user_id=None,
            redirect_uri=REDIRECT_URI,
            completion_url="https://app.example.com/mcp/oauth/complete",
        )


# --------------------------------------------------------------------------- #
# exchange
# --------------------------------------------------------------------------- #


def _seed_state(
    store: dict[str, _FakeState],
    *,
    state: str = "state-xyz",
    server: McpServerRecord,
    credential_scope: str = "tenant",
    user_id: str | None = None,
    redirect_uri: str = REDIRECT_URI,
    expires_in: int = 600,
    consumed: bool = False,
    scopes: str | None = "read write",
    grant_types_supported: list[str] | None = None,
) -> _FakeState:
    payload = encrypt_mcp_credential_payload(
        {
            "code_verifier": "verifier-" + "a" * 40,
            "client_info": {
                "client_id": "client-abc",
                "redirect_uris": [redirect_uri],
                "token_endpoint_auth_method": "none",
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
            },
            "token_endpoint": f"{AUTH_ISSUER}/token",
            "authorization_server": AUTH_ISSUER,
            "resource": server.oauth_resource_indicator,
            "scopes": scopes,
            "grant_types_supported": grant_types_supported,
            "client_setup_fingerprint": oauth_flow.oauth_client_setup_fingerprint(
                oauth_issuer=server.oauth_issuer,
                oauth_client_id=server.oauth_client_id,
                oauth_scopes=server.oauth_scopes,
                oauth_client_secret_encrypted=None,
            ),
        },
        associated_data=secret_associated_data("mcp_flow", state_hash(state), server.id, user_id),
    )
    now = utc_now_aware()
    row = _FakeState(
        state=state,
        server=server,
        server_id=server.id,
        credential_scope=credential_scope,
        user_id=user_id,
        redirect_uri=redirect_uri,
        encrypted_payload=payload,
        expires_at=now + timedelta(seconds=expires_in),
        consumed_at=now if consumed else None,
        created_at=now,
    )
    store[state] = row
    return row


def _capture_upsert(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    captured: dict[str, Any] = {}

    async def _upsert(**kwargs: Any) -> McpCredentialRecord:
        captured.update(kwargs)
        return McpCredentialRecord(
            id=str(uuid.uuid4()),
            server_id=kwargs["server_id"],
            credential_scope=kwargs["credential_scope"],
            user_id=kwargs["user_id"],
            auth_type=kwargs["auth_type"],
            encrypted_payload=encrypt_mcp_credential_payload(
                kwargs["payload"],
                associated_data=secret_associated_data(
                    "mcp_credential",
                    kwargs["server_id"],
                    kwargs["credential_scope"],
                    kwargs["user_id"],
                    kwargs["auth_type"],
                ),
            ),
            status=kwargs["status"],
            background_safe=kwargs["background_safe"],
            refreshable=kwargs["refreshable"],
            oauth_grant_id=str(uuid.uuid4()),
        )

    monkeypatch.setattr(McpService, "upsert_credential", staticmethod(_upsert))
    return captured


@pytest.mark.protected_behavior("security-0320")
@pytest.mark.parametrize(
    "grants,refreshable",
    [(None, True), (["authorization_code"], False), (["authorization_code", "refresh_token"], True)],
)
@pytest.mark.parametrize("configured_resource", [None, "https://api.example.com"])
async def test_exchange_happy_path_persists_credential(
    monkeypatch: pytest.MonkeyPatch, grants, refreshable, configured_resource: str | None
) -> None:
    server = _server(oauth_resource=configured_resource)
    expected_resource = configured_resource or ENDPOINT_URL
    store: dict[str, _FakeState] = {}
    _seed_state(store, server=server, credential_scope="user", user_id="auth0|owner", grant_types_supported=grants)
    captured = _capture_upsert(monkeypatch)
    session = _FakeSession(store)

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == f"{AUTH_ISSUER}/token"
        body = dict(httpx.QueryParams(request.content.decode()))
        assert body["grant_type"] == "authorization_code"
        assert body["code"] == "auth-code-1"
        assert body["code_verifier"].startswith("verifier-")
        assert body["resource"] == expected_resource
        return _json_response(
            {
                "access_token": "tok-access",
                "token_type": "Bearer",
                "refresh_token": "tok-refresh",
                "expires_in": 3600,
                "scope": "read write",
            }
        )

    async with _client_from_handler(handler) as client:
        result = await exchange_authorization_pending_completion(
            server=server,
            credential_scope="user",
            user_id="auth0|owner",
            code="auth-code-1",
            state="state-xyz",
            redirect_uri=REDIRECT_URI,
            client=client,
            session=session,
        )

    assert result.credential.auth_type == "oauth"
    assert captured["auth_type"] == "oauth"
    assert captured["refreshable"] is refreshable
    assert captured["payload"]["grant_types_supported"] == grants
    assert captured["background_safe"] is False
    assert captured["status"] == "pending_projection"
    payload = captured["payload"]
    assert set(payload) == {
        "tokens",
        "client_info",
        "authorization_server",
        "resource",
        "token_endpoint",
        "grant_types_supported",
        "revocation_endpoint",
    }
    assert payload["tokens"]["access_token"] == "tok-access"
    assert payload["tokens"]["token_type"] == "Bearer"
    assert payload["tokens"]["refresh_token"] == "tok-refresh"
    assert payload["tokens"]["scope"] == "read write"
    assert payload["tokens"]["expires_at"].endswith("+00:00")
    assert payload["resource"] == expected_resource
    assert payload["authorization_server"] == AUTH_ISSUER
    # token_endpoint is now persisted at exchange time for the runtime refresh path.
    assert payload["token_endpoint"] == f"{AUTH_ISSUER}/token"
    # state consumed
    assert store["state-xyz"].consumed_at is not None


@pytest.mark.protected_behavior("security-0325")
async def test_exchange_user_scope_forces_interactive_only(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _server()
    store: dict[str, _FakeState] = {}
    _seed_state(store, server=server, credential_scope="user", user_id="auth0|u1")
    captured = _capture_upsert(monkeypatch)
    session = _FakeSession(store)

    def handler(request: httpx.Request) -> httpx.Response:
        return _json_response({"access_token": "tok", "token_type": "Bearer"})

    async with _client_from_handler(handler) as client:
        await exchange_authorization_pending_completion(
            server=server,
            credential_scope="user",
            user_id="auth0|u1",
            code="c",
            state="state-xyz",
            redirect_uri=REDIRECT_URI,
            client=client,
            session=session,
        )

    assert captured["background_safe"] is False
    assert captured["refreshable"] is False  # no refresh_token returned


@pytest.mark.protected_behavior("security-0319")
async def test_exchange_consume_once(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _server()
    store: dict[str, _FakeState] = {}
    _seed_state(store, server=server, credential_scope="user", user_id="auth0|owner")
    _capture_upsert(monkeypatch)
    session = _FakeSession(store)

    def handler(request: httpx.Request) -> httpx.Response:
        return _json_response({"access_token": "tok", "token_type": "Bearer"})

    async with _client_from_handler(handler) as client:
        await exchange_authorization_pending_completion(
            server=server,
            credential_scope="user",
            user_id="auth0|owner",
            code="c",
            state="state-xyz",
            redirect_uri=REDIRECT_URI,
            client=client,
            session=session,
        )
        with pytest.raises(McpOauthFlowError, match="Invalid or expired"):
            await exchange_authorization_pending_completion(
                server=server,
                credential_scope="user",
                user_id="auth0|owner",
                code="c",
                state="state-xyz",
                redirect_uri=REDIRECT_URI,
                client=client,
                session=session,
            )


@pytest.mark.protected_behavior("security-0322")
async def test_exchange_rejects_expired_state(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _server()
    store: dict[str, _FakeState] = {}
    _seed_state(store, server=server, credential_scope="user", user_id="auth0|owner", expires_in=-1)
    _capture_upsert(monkeypatch)
    session = _FakeSession(store)

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("no token exchange for expired state")

    async with _client_from_handler(handler) as client:
        with pytest.raises(McpOauthFlowError, match="Invalid or expired"):
            await exchange_authorization_pending_completion(
                server=server,
                credential_scope="user",
                user_id="auth0|owner",
                code="c",
                state="state-xyz",
                redirect_uri=REDIRECT_URI,
                client=client,
                session=session,
            )


@pytest.mark.protected_behavior("security-0323")
async def test_exchange_rejects_redirect_uri_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _server()
    store: dict[str, _FakeState] = {}
    _seed_state(store, server=server, credential_scope="user", user_id="auth0|owner")
    _capture_upsert(monkeypatch)
    session = _FakeSession(store)

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("no token exchange on mismatch")

    async with _client_from_handler(handler) as client:
        with pytest.raises(McpOauthFlowError, match="Invalid or expired"):
            await exchange_authorization_pending_completion(
                server=server,
                credential_scope="user",
                user_id="auth0|owner",
                code="c",
                state="state-xyz",
                redirect_uri="https://app.example.com/other",
                client=client,
                session=session,
            )


@pytest.mark.protected_behavior("security-0321")
async def test_exchange_rejects_different_user(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _server()
    store: dict[str, _FakeState] = {}
    _seed_state(store, server=server, credential_scope="user", user_id="auth0|owner")
    _capture_upsert(monkeypatch)
    session = _FakeSession(store)

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("no token exchange for wrong user")

    async with _client_from_handler(handler) as client:
        with pytest.raises(McpOauthFlowError, match="Invalid or expired"):
            await exchange_authorization_pending_completion(
                server=server,
                credential_scope="user",
                user_id="auth0|intruder",
                code="c",
                state="state-xyz",
                redirect_uri=REDIRECT_URI,
                client=client,
                session=session,
            )


@pytest.mark.protected_behavior("security-0324")
async def test_exchange_token_endpoint_error_is_redacted(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _server()
    store: dict[str, _FakeState] = {}
    _seed_state(store, server=server, credential_scope="user", user_id="auth0|owner")
    _capture_upsert(monkeypatch)
    session = _FakeSession(store)

    def handler(request: httpx.Request) -> httpx.Response:
        return _json_response({"error": "invalid_grant"}, status_code=400)

    async with _client_from_handler(handler) as client:
        with pytest.raises(McpOauthFlowError, match="HTTP 400"):
            await exchange_authorization_pending_completion(
                server=server,
                credential_scope="user",
                user_id="auth0|owner",
                code="c",
                state="state-xyz",
                redirect_uri=REDIRECT_URI,
                client=client,
                session=session,
            )


# --------------------------------------------------------------------------- #
# peek
# --------------------------------------------------------------------------- #


@pytest.mark.protected_behavior("security-0328")
async def test_peek_oauth_state_returns_binding() -> None:
    server = _server()
    store: dict[str, _FakeState] = {}
    _seed_state(store, server=server, credential_scope="user", user_id="auth0|u1")
    session = _FakeSession(store)

    binding = await peek_oauth_state(state="state-xyz", session=session)
    assert binding is not None
    assert binding.server_id == server.id
    assert binding.credential_scope == "user"
    assert binding.user_id == "auth0|u1"
    assert binding.redirect_uri == REDIRECT_URI


@pytest.mark.protected_behavior("security-0327")
async def test_peek_oauth_state_none_for_consumed() -> None:
    server = _server()
    store: dict[str, _FakeState] = {}
    _seed_state(store, server=server, credential_scope="tenant", consumed=True)
    session = _FakeSession(store)

    assert await peek_oauth_state(state="state-xyz", session=session) is None


class TestTokenEndpointClientAuthentication:
    """RFC 6749 section 2.3: exactly one client authentication method per request.

    Regression coverage for a live failure: providers that advertise
    ``client_secret_basic`` (Linear) rejected the exchange with
    ``invalid_request: Client must not use multiple authentication methods``
    because ``client_id`` was sent in the form body alongside the Basic header.
    Providers advertising only ``none`` never exercised this path.
    """

    @staticmethod
    def _apply(auth_method: str, *, client_secret: str | None = "s3cret") -> tuple[dict, dict]:
        client_info = OAuthClientInformationFull.model_validate(
            {
                "client_id": "client-1",
                "redirect_uris": [REDIRECT_URI],
                "token_endpoint_auth_method": auth_method,
                **({"client_secret": client_secret} if client_secret else {}),
            }
        )
        data: dict[str, str] = {"grant_type": "authorization_code", "client_id": "client-1"}
        headers: dict[str, str] = {}
        apply_client_authentication(client_info=client_info, data=data, headers=headers)
        return data, headers

    @pytest.mark.protected_behavior("security-0308")
    def test_basic_auth_does_not_also_send_client_id_in_the_body(self) -> None:
        data, headers = self._apply("client_secret_basic")

        assert headers["Authorization"].startswith("Basic ")
        assert "client_id" not in data
        assert "client_secret" not in data

    @pytest.mark.protected_behavior("security-0309")
    def test_client_secret_post_keeps_client_id_and_adds_the_secret(self) -> None:
        data, headers = self._apply("client_secret_post")

        assert "Authorization" not in headers
        assert data["client_id"] == "client-1"
        assert data["client_secret"] == "s3cret"

    @pytest.mark.protected_behavior("security-0310")
    def test_public_client_keeps_client_id_as_its_only_identifier(self) -> None:
        data, headers = self._apply("none", client_secret=None)

        assert "Authorization" not in headers
        assert data["client_id"] == "client-1"
        assert "client_secret" not in data


class TestProviderOauthErrorSurfacing:
    """A bare status code is not diagnosable; surface the RFC 6749 error body."""

    @pytest.mark.protected_behavior("security-0306")
    def test_reports_the_provider_error_code_and_description(self) -> None:
        response = httpx.Response(
            400,
            json={
                "error": "invalid_request",
                "error_description": "Client must not use multiple authentication methods",
            },
        )

        assert oauth_flow.provider_oauth_error(response) == (
            "invalid_request: Client must not use multiple authentication methods"
        )

    @pytest.mark.protected_behavior("security-0305")
    def test_reports_the_error_code_alone_when_no_description(self) -> None:
        assert oauth_flow.provider_oauth_error(httpx.Response(400, json={"error": "invalid_grant"})) == (
            "invalid_grant"
        )

    @pytest.mark.protected_behavior("security-0307")
    def test_tolerates_a_non_oauth_error_body(self) -> None:
        assert oauth_flow.provider_oauth_error(httpx.Response(500, text="<html>oops</html>")) == ("no OAuth error body")


pytestmark = pytest.mark.usefixtures("mcp_secret_tenant")
