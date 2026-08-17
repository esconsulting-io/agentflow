"""Interactive MCP OAuth 2.1 authorization-code flow (server side).

This module owns the operator/user-facing authorization flow for MCP servers
that require OAuth: authorization-server discovery (RFC 9728 + RFC 8414),
client resolution (pre-registered or RFC 7591 dynamic registration), the
PKCE-protected authorization-request start, and the token exchange that
persists a credential through ``McpService``.

It deliberately does NOT cover the runtime ``OAuthClientProvider`` wiring or
token refresh — those belong to a later change. Every outbound URL fetched here
(metadata discovery, dynamic registration, token endpoint) is routed through
the same SSRF guard the MCP client uses (``assert_url_fetch_allowed``).

All externally visible error messages are redacted; tokens, authorization
codes, PKCE verifiers, and client secrets are never logged.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timedelta
import secrets
from typing import Any, cast
from urllib.parse import quote, urlencode, urlsplit

import httpx
from mcp.client.auth import PKCEParameters
from mcp.client.auth.utils import (
    build_oauth_authorization_server_metadata_discovery_urls,
    build_protected_resource_metadata_discovery_urls,
    extract_resource_metadata_from_www_auth,
)
from mcp.shared.auth import (
    OAuthClientInformationFull,
    OAuthClientMetadata,
    OAuthMetadata,
    OAuthToken,
    ProtectedResourceMetadata,
)
from mcp.shared.auth_utils import resource_url_from_server_url
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from framework.database.connection import get_database
from framework.database.migration_models import McpOauthState
from framework.knowledge.sources.url_safety import UnsafeUrlError, assert_url_fetch_allowed
from framework.logging.enhanced_logger import get_logger
from framework.mcp.credentials import (
    McpCredentialRecord,
    decrypt_mcp_credential_payload,
    encrypt_mcp_credential_payload,
)
from framework.mcp.models import (
    CredentialScope,
    McpServerRecord,
    parse_oauth_expires_at,
)
from framework.mcp.service import McpService, McpServiceError
from framework.security.redaction import redact_text
from framework.utils.datetime_utils import utc_now_aware, utc_now_naive

logger = get_logger()

OAUTH_STATE_TTL_SECONDS = 10 * 60
_STATE_INSERT_ATTEMPTS = 3
_HTTP_TIMEOUT_SECONDS = 15.0
_CLIENT_NAME = "AgentFlow"
_TOKEN_AUTH_PREFERENCE = ("client_secret_basic", "client_secret_post", "none")


class McpOauthFlowError(ValueError):
    """Raised when the MCP OAuth authorization flow cannot proceed.

    Messages are safe to surface to a 4xx response (already redacted at raise
    sites that interpolate remote diagnostics).
    """


def _redacted(message: str) -> McpOauthFlowError:
    return McpOauthFlowError(redact_text(message))


_LOCALHOST_HOSTNAMES = frozenset({"localhost", "127.0.0.1", "::1"})
_HTTPS_SINGLE_LABEL_WILDCARD_PREFIX = "https://*."


def _parse_allowed_origins(raw: str) -> list[str]:
    """Parse the comma-separated redirect-origin allowlist into exact origins."""
    return [origin.strip() for origin in raw.split(",") if origin.strip()]


def _origin_of(redirect_uri: str) -> str:
    parsed = urlsplit(redirect_uri)
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"


def _matches_allowed_origin(origin: str, allowed_origins: list[str]) -> bool:
    if origin in allowed_origins:
        return True

    parsed = urlsplit(origin)
    hostname = parsed.hostname
    try:
        port = parsed.port
    except ValueError:
        return False
    if parsed.scheme != "https" or hostname is None or parsed.netloc != hostname or port is not None:
        return False

    for allowed_origin in allowed_origins:
        if not allowed_origin.startswith(_HTTPS_SINGLE_LABEL_WILDCARD_PREFIX):
            continue
        hostname_suffix = allowed_origin.removeprefix(_HTTPS_SINGLE_LABEL_WILDCARD_PREFIX).lower()
        if (
            not hostname_suffix
            or hostname_suffix.startswith(".")
            or hostname_suffix.endswith(".")
            or any(character in hostname_suffix for character in "/?#:@")
        ):
            continue
        tenant_label = hostname.removesuffix(f".{hostname_suffix}")
        if tenant_label != hostname and tenant_label and "." not in tenant_label:
            return True
    return False


def validate_redirect_uri(redirect_uri: str, *, allowed_origins_raw: str) -> str:
    """Validate an interactive redirect_uri against the configured allowlist.

    The redirect_uri's exact origin must be a member of the operator-configured
    allowlist AND the URI must use https (http is permitted only for localhost).
    An empty allowlist is an operator-configuration error: the flow is disabled
    until origins are configured.

    Raises ``McpOauthFlowError`` (4xx-able) on any violation.
    """
    if not isinstance(redirect_uri, str) or redirect_uri != redirect_uri.strip() or not redirect_uri:
        raise McpOauthFlowError("redirect_uri must be a non-empty unpadded string")
    allowed_origins = _parse_allowed_origins(allowed_origins_raw)
    if not allowed_origins:
        raise McpOauthFlowError("MCP OAuth redirect origins are not configured; set MCP_OAUTH_ALLOWED_REDIRECT_ORIGINS")
    parsed = urlsplit(redirect_uri)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise McpOauthFlowError("redirect_uri must use http or https")
    hostname = (parsed.hostname or "").lower()
    if not hostname:
        raise McpOauthFlowError("redirect_uri must include a host")
    if parsed.fragment:
        raise McpOauthFlowError("redirect_uri must not include a fragment")
    is_localhost = hostname in _LOCALHOST_HOSTNAMES
    if scheme != "https" and not is_localhost:
        raise McpOauthFlowError("redirect_uri must use https (http is allowed only for localhost)")
    if not _matches_allowed_origin(_origin_of(redirect_uri), allowed_origins):
        raise McpOauthFlowError("redirect_uri origin is not in the configured allowlist")
    return redirect_uri


async def _guarded_url(url: str, *, field_name: str) -> str:
    """Return the SSRF-guarded form of ``url`` or raise a redacted flow error."""
    if not isinstance(url, str) or not url:
        raise _redacted(f"{field_name} must be a non-empty URL")
    try:
        return await assert_url_fetch_allowed(url)
    except UnsafeUrlError as exc:
        raise _redacted(f"{field_name} is not an allowed URL: {exc}") from exc


def _http_client() -> httpx.AsyncClient:
    # follow_redirects=False so every hop is re-validated by the SSRF guard.
    return httpx.AsyncClient(follow_redirects=False, timeout=httpx.Timeout(_HTTP_TIMEOUT_SECONDS))


@dataclass(frozen=True)
class _DiscoveredAuthorizationServer:
    """Resolved authorization-server endpoints for an MCP server."""

    authorization_server: str
    authorization_endpoint: str
    token_endpoint: str
    registration_endpoint: str | None
    token_endpoint_auth_methods_supported: tuple[str, ...]
    scopes_supported: tuple[str, ...]


@dataclass(frozen=True)
class _ResolvedClient:
    """Resolved OAuth client (pre-registered or dynamically registered)."""

    client_info: OAuthClientInformationFull


async def _fetch_oauth_metadata(client: httpx.AsyncClient, url: str) -> OAuthMetadata | None:
    guarded = await _guarded_url(url, field_name="OAuth metadata endpoint")
    try:
        response = await client.get(guarded, headers={"Accept": "application/json"})
    except httpx.HTTPError as exc:
        raise _redacted(f"OAuth metadata request failed: {exc}") from exc
    if response.status_code != 200:
        return None
    try:
        return OAuthMetadata.model_validate_json(response.content)
    except ValueError:
        return None


async def _fetch_protected_resource_metadata(client: httpx.AsyncClient, url: str) -> ProtectedResourceMetadata | None:
    guarded = await _guarded_url(url, field_name="protected resource metadata endpoint")
    try:
        response = await client.get(guarded, headers={"Accept": "application/json"})
    except httpx.HTTPError as exc:
        raise _redacted(f"Protected resource metadata request failed: {exc}") from exc
    if response.status_code != 200:
        return None
    try:
        return ProtectedResourceMetadata.model_validate_json(response.content)
    except ValueError:
        return None


async def _probe_resource_metadata_url(client: httpx.AsyncClient, endpoint_url: str) -> str | None:
    """Unauthenticated probe of the MCP endpoint to read the 401 challenge.

    Returns the ``resource_metadata`` URL advertised in the ``WWW-Authenticate``
    header (RFC 9728), or ``None`` when the server does not advertise one.
    """
    guarded = await _guarded_url(endpoint_url, field_name="MCP endpoint")
    try:
        response = await client.post(
            guarded,
            headers={"Accept": "application/json, text/event-stream"},
            json={"jsonrpc": "2.0", "id": "auth-probe", "method": "ping"},
        )
    except httpx.HTTPError as exc:
        raise _redacted(f"MCP endpoint probe failed: {exc}") from exc
    return extract_resource_metadata_from_www_auth(response)


async def _discover_authorization_server_url(client: httpx.AsyncClient, server: McpServerRecord) -> str:
    """Resolve the authorization-server issuer URL for ``server``."""
    if server.oauth_issuer is not None:
        return server.oauth_issuer

    www_auth_url = await _probe_resource_metadata_url(client, server.endpoint_url)
    discovery_urls = build_protected_resource_metadata_discovery_urls(www_auth_url, server.endpoint_url)
    protected_resource: ProtectedResourceMetadata | None = None
    for candidate in discovery_urls:
        protected_resource = await _fetch_protected_resource_metadata(client, candidate)
        if protected_resource is not None:
            break
    if protected_resource is None or not protected_resource.authorization_servers:
        raise _redacted(
            "MCP server did not advertise an OAuth authorization server; configure oauth_issuer on the server"
        )
    return str(protected_resource.authorization_servers[0])


async def discover_authorization_server(
    server: McpServerRecord,
    *,
    client: httpx.AsyncClient | None = None,
) -> _DiscoveredAuthorizationServer:
    """Discover the authorization-server endpoints for an MCP server.

    Honors an explicit ``server.oauth_issuer`` and otherwise probes the MCP
    endpoint for an RFC 9728 protected-resource document, then fetches RFC 8414
    authorization-server metadata. SSRF-guards every fetched URL.
    """
    owns_client = client is None
    http = client or _http_client()
    try:
        authorization_server_url = await _discover_authorization_server_url(http, server)
        metadata: OAuthMetadata | None = None
        for candidate in build_oauth_authorization_server_metadata_discovery_urls(
            authorization_server_url, server.endpoint_url
        ):
            metadata = await _fetch_oauth_metadata(http, candidate)
            if metadata is not None:
                break
        if metadata is None:
            # Missing required authorization_endpoint/token_endpoint also fails parsing here.
            raise _redacted("Could not fetch valid OAuth authorization-server metadata")
        authorization_endpoint = await _guarded_url(
            str(metadata.authorization_endpoint), field_name="authorization_endpoint"
        )
        token_endpoint = await _guarded_url(str(metadata.token_endpoint), field_name="token_endpoint")
        registration_endpoint: str | None = None
        if metadata.registration_endpoint is not None:
            registration_endpoint = await _guarded_url(
                str(metadata.registration_endpoint), field_name="registration_endpoint"
            )
        auth_methods = tuple(metadata.token_endpoint_auth_methods_supported or ())
        scopes_supported = tuple(metadata.scopes_supported or ())
        return _DiscoveredAuthorizationServer(
            authorization_server=str(metadata.issuer),
            authorization_endpoint=authorization_endpoint,
            token_endpoint=token_endpoint,
            registration_endpoint=registration_endpoint,
            token_endpoint_auth_methods_supported=auth_methods,
            scopes_supported=scopes_supported,
        )
    finally:
        if owns_client:
            await http.aclose()


def select_token_endpoint_auth_method(
    *,
    supported: tuple[str, ...],
    has_secret: bool,
) -> str:
    """Pick a token-endpoint auth method honoring server support + our capability."""
    if not has_secret:
        return "none"
    for method in _TOKEN_AUTH_PREFERENCE:
        if method == "none":
            continue
        if not supported or method in supported:
            return method
    # Server advertised methods but none we support: fall back to body-posting.
    return "client_secret_post"


async def resolve_client(
    *,
    server: McpServerRecord,
    discovered: _DiscoveredAuthorizationServer,
    redirect_uri: str,
    client: httpx.AsyncClient | None = None,
) -> _ResolvedClient:
    """Resolve the OAuth client to use for ``server``.

    Pre-registered client config (``server.oauth_client_id``) wins. Otherwise,
    if the authorization server exposes a registration endpoint, perform RFC
    7591 dynamic client registration. If neither is available, raise.
    """
    if server.oauth_client_id is not None:
        client_secret: str | None = None
        if server.has_oauth_client_secret:
            stored = await McpService.get_server_oauth_client_secret(server.id)
            if stored is None:
                raise _redacted("MCP server is marked as having an OAuth client secret but none is stored")
            client_secret = stored
        auth_method = select_token_endpoint_auth_method(
            supported=discovered.token_endpoint_auth_methods_supported,
            has_secret=client_secret is not None,
        )
        try:
            client_info = OAuthClientInformationFull(
                client_id=server.oauth_client_id,
                client_secret=client_secret,
                redirect_uris=[redirect_uri],
                token_endpoint_auth_method=auth_method,
                grant_types=["authorization_code", "refresh_token"],
                response_types=["code"],
                scope=server.oauth_scopes,
            )
        except ValueError as exc:
            raise _redacted(f"Pre-registered OAuth client config is invalid: {exc}") from exc
        return _ResolvedClient(client_info=client_info)

    if discovered.registration_endpoint is None:
        raise _redacted(
            "MCP server requires a pre-registered OAuth client; configure oauth_client_id "
            "or use an authorization server that supports dynamic client registration"
        )

    auth_method = select_token_endpoint_auth_method(
        supported=discovered.token_endpoint_auth_methods_supported,
        has_secret=True,
    )
    try:
        client_metadata = OAuthClientMetadata(
            redirect_uris=[redirect_uri],
            token_endpoint_auth_method=auth_method,
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
            scope=server.oauth_scopes,
            client_name=_CLIENT_NAME,
        )
    except ValueError as exc:
        raise _redacted(f"OAuth client registration metadata is invalid: {exc}") from exc

    registration_data = client_metadata.model_dump(by_alias=True, mode="json", exclude_none=True)
    owns_client = client is None
    http = client or _http_client()
    try:
        guarded = await _guarded_url(discovered.registration_endpoint, field_name="registration_endpoint")
        try:
            response = await http.post(
                guarded,
                json=registration_data,
                headers={"Content-Type": "application/json", "Accept": "application/json"},
            )
        except httpx.HTTPError as exc:
            raise _redacted(f"Dynamic client registration request failed: {exc}") from exc
        if response.status_code not in (200, 201):
            raise _redacted(f"Dynamic client registration failed: HTTP {response.status_code}")
        try:
            client_info = OAuthClientInformationFull.model_validate_json(response.content)
        except ValueError as exc:
            raise _redacted(f"Dynamic client registration returned an invalid response: {exc}") from exc
    finally:
        if owns_client:
            await http.aclose()
    if not client_info.client_id:
        raise _redacted("Dynamic client registration did not return a client_id")
    return _ResolvedClient(client_info=client_info)


def _resource_for_server(server: McpServerRecord) -> str:
    return resource_url_from_server_url(server.endpoint_url)


def _scope_for_flow(*, server: McpServerRecord, discovered: _DiscoveredAuthorizationServer) -> str | None:
    if server.oauth_scopes is not None:
        return server.oauth_scopes
    if discovered.scopes_supported:
        return " ".join(discovered.scopes_supported)
    return None


async def _delete_expired_states(session: AsyncSession, *, now_naive: datetime) -> None:
    await session.execute(sa.delete(McpOauthState).where(McpOauthState.expires_at < now_naive))


@dataclass(frozen=True)
class StartAuthorizationResult:
    authorization_url: str
    state: str
    expires_at: datetime


async def start_authorization(
    *,
    server: McpServerRecord,
    credential_scope: CredentialScope,
    user_id: str | None,
    redirect_uri: str,
    client: httpx.AsyncClient | None = None,
    session: AsyncSession | None = None,
) -> StartAuthorizationResult:
    """Begin the authorization-code flow: discover, resolve client, persist state, build URL."""
    if credential_scope == "tenant" and user_id is not None:
        raise _redacted("Tenant-scoped MCP OAuth flows must not bind a user_id")
    if credential_scope == "user" and (not isinstance(user_id, str) or user_id != user_id.strip() or not user_id):
        raise _redacted("User-scoped MCP OAuth flows require a non-empty user_id")
    if not isinstance(redirect_uri, str) or not redirect_uri:
        raise _redacted("redirect_uri must be a non-empty string")

    owns_client = client is None
    http = client or _http_client()
    try:
        discovered = await discover_authorization_server(server, client=http)
        resolved = await resolve_client(
            server=server,
            discovered=discovered,
            redirect_uri=redirect_uri,
            client=http,
        )
    finally:
        if owns_client:
            await http.aclose()

    pkce = PKCEParameters.generate()
    resource = _resource_for_server(server)
    scope = _scope_for_flow(server=server, discovered=discovered)
    client_info_dump = resolved.client_info.model_dump(by_alias=True, mode="json", exclude_none=True)
    encrypted_payload = encrypt_mcp_credential_payload(
        {
            "code_verifier": pkce.code_verifier,
            "client_info": client_info_dump,
            "token_endpoint": discovered.token_endpoint,
            "authorization_server": discovered.authorization_server,
            "resource": resource,
            "scopes": scope,
        }
    )
    if encrypted_payload is None:  # pragma: no cover - payload is never None here
        raise _redacted("Failed to encrypt MCP OAuth state payload")

    now_naive = utc_now_naive()
    expires_at_aware = utc_now_aware() + timedelta(seconds=OAUTH_STATE_TTL_SECONDS)
    expires_at_naive = now_naive + timedelta(seconds=OAUTH_STATE_TTL_SECONDS)

    async def persist(session: AsyncSession) -> str:
        await _delete_expired_states(session, now_naive=now_naive)
        for _attempt in range(_STATE_INSERT_ATTEMPTS):
            state = secrets.token_urlsafe(48)
            session.add(
                McpOauthState(
                    state=state,
                    server_id=server.id,
                    credential_scope=credential_scope,
                    user_id=user_id,
                    redirect_uri=redirect_uri,
                    encrypted_payload=encrypted_payload,
                    expires_at=expires_at_naive,
                    created_at=now_naive,
                )
            )
            try:
                await session.commit()
                return state
            except IntegrityError:
                await session.rollback()
        raise _redacted("Could not allocate a unique MCP OAuth state")

    if session is not None:
        state = await persist(session)
    else:
        async with (await get_database()).async_session_factory() as raw_session:
            state = await persist(cast(AsyncSession, raw_session))

    auth_params: dict[str, str] = {
        "response_type": "code",
        "client_id": str(resolved.client_info.client_id),
        "redirect_uri": redirect_uri,
        "state": state,
        "code_challenge": pkce.code_challenge,
        "code_challenge_method": "S256",
        "resource": resource,
    }
    if scope:
        auth_params["scope"] = scope
    authorization_url = f"{discovered.authorization_endpoint}?{urlencode(auth_params)}"
    return StartAuthorizationResult(
        authorization_url=authorization_url,
        state=state,
        expires_at=expires_at_aware,
    )


@dataclass(frozen=True)
class OauthStateBinding:
    """Non-secret identity of a persisted OAuth state row (for authz gating)."""

    server_id: str
    credential_scope: CredentialScope
    user_id: str | None
    redirect_uri: str


async def peek_oauth_state(*, state: str, session: AsyncSession | None = None) -> OauthStateBinding | None:
    """Return the non-secret binding of an OAuth state row without consuming it.

    Used by the exchange endpoint to authorize the caller against the scope and
    initiator that *started* the flow before attempting consume-once exchange.
    Returns ``None`` when the state is unknown, already consumed, or expired.
    """
    if not isinstance(state, str) or not state:
        return None
    now_naive = utc_now_naive()

    async def fetch(read_session: AsyncSession) -> OauthStateBinding | None:
        result = await read_session.execute(sa.select(McpOauthState).where(McpOauthState.state == state))
        row: Any = result.scalar_one_or_none()
        if row is None or row.consumed_at is not None or row.expires_at <= now_naive:
            return None
        return OauthStateBinding(
            server_id=str(row.server_id),
            credential_scope=cast(CredentialScope, row.credential_scope),
            user_id=row.user_id,
            redirect_uri=row.redirect_uri,
        )

    if session is not None:
        return await fetch(session)
    async with (await get_database()).async_session_factory() as raw_session:
        return await fetch(cast(AsyncSession, raw_session))


@dataclass(frozen=True)
class _ConsumedState:
    server_id: str
    credential_scope: CredentialScope
    user_id: str | None
    redirect_uri: str
    code_verifier: str
    client_info: dict[str, Any]
    token_endpoint: str
    authorization_server: str | None
    resource: str | None
    scopes: str | None


async def _consume_state(
    session: AsyncSession,
    *,
    server_id: str,
    credential_scope: CredentialScope,
    user_id: str | None,
    state: str,
    redirect_uri: str,
) -> _ConsumedState:
    now_naive = utc_now_naive()
    result = await session.execute(sa.select(McpOauthState).where(McpOauthState.state == state).with_for_update())
    row: Any = result.scalar_one_or_none()
    if (
        row is None
        or str(row.server_id) != server_id
        or row.credential_scope != credential_scope
        or row.user_id != user_id
        or row.redirect_uri != redirect_uri
        or row.consumed_at is not None
        or row.expires_at <= now_naive
    ):
        raise _redacted("Invalid or expired MCP OAuth state")
    payload = decrypt_mcp_credential_payload(row.encrypted_payload)
    if not isinstance(payload, dict):
        raise _redacted("MCP OAuth state payload is malformed")
    try:
        code_verifier = payload["code_verifier"]
        client_info = payload["client_info"]
        token_endpoint = payload["token_endpoint"]
    except KeyError as exc:
        raise _redacted(f"MCP OAuth state payload is missing required field: {exc}") from exc
    if not isinstance(code_verifier, str) or not code_verifier:
        raise _redacted("MCP OAuth state payload code_verifier is invalid")
    if not isinstance(client_info, dict):
        raise _redacted("MCP OAuth state payload client_info is invalid")
    if not isinstance(token_endpoint, str) or not token_endpoint:
        raise _redacted("MCP OAuth state payload token_endpoint is invalid")
    authorization_server = payload.get("authorization_server")
    resource = payload.get("resource")
    scopes = payload.get("scopes")
    row.consumed_at = now_naive
    return _ConsumedState(
        server_id=server_id,
        credential_scope=credential_scope,
        user_id=user_id,
        redirect_uri=redirect_uri,
        code_verifier=code_verifier,
        client_info=client_info,
        token_endpoint=token_endpoint,
        authorization_server=authorization_server if isinstance(authorization_server, str) else None,
        resource=resource if isinstance(resource, str) else None,
        scopes=scopes if isinstance(scopes, str) else None,
    )


def apply_client_authentication(
    *,
    client_info: OAuthClientInformationFull,
    data: dict[str, str],
    headers: dict[str, str],
) -> None:
    """Apply the stored token-endpoint client authentication in place.

    Honors ``client_info.token_endpoint_auth_method`` (basic → post → none).
    Shared by the authorization_code exchange and the refresh_token grant so
    both paths authenticate the client identically.
    """
    auth_method = client_info.token_endpoint_auth_method
    if auth_method == "client_secret_basic" and client_info.client_id and client_info.client_secret:
        encoded_id = quote(str(client_info.client_id), safe="")
        encoded_secret = quote(str(client_info.client_secret), safe="")
        credentials = base64.b64encode(f"{encoded_id}:{encoded_secret}".encode()).decode()
        headers["Authorization"] = f"Basic {credentials}"
    elif auth_method == "client_secret_post" and client_info.client_secret:
        data["client_secret"] = str(client_info.client_secret)
    # auth_method == "none": no client authentication added.


def _prepare_token_request(
    *,
    consumed: _ConsumedState,
    code: str,
) -> tuple[dict[str, str], dict[str, str]]:
    """Build form data + headers for the authorization_code token exchange."""
    try:
        client_info = OAuthClientInformationFull.model_validate(consumed.client_info)
    except ValueError as exc:
        raise _redacted(f"Stored OAuth client info is invalid: {exc}") from exc

    data: dict[str, str] = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": consumed.redirect_uri,
        "code_verifier": consumed.code_verifier,
    }
    if client_info.client_id:
        data["client_id"] = str(client_info.client_id)
    if consumed.resource:
        data["resource"] = consumed.resource

    headers = {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}
    apply_client_authentication(client_info=client_info, data=data, headers=headers)
    return data, headers


def _credential_payload_from_token(
    *,
    token: OAuthToken,
    client_info: dict[str, Any],
    authorization_server: str | None,
    resource: str | None,
    token_endpoint: str | None,
) -> dict[str, Any]:
    tokens: dict[str, Any] = {
        "access_token": token.access_token,
        "token_type": "Bearer",
    }
    if token.refresh_token:
        tokens["refresh_token"] = token.refresh_token
    if token.scope:
        tokens["scope"] = token.scope
    if token.expires_in is not None:
        expires_at = utc_now_aware() + timedelta(seconds=int(token.expires_in))
        tokens["expires_at"] = expires_at.isoformat()
    payload: dict[str, Any] = {
        "tokens": tokens,
        "client_info": client_info,
        "authorization_server": authorization_server,
        "resource": resource,
        "token_endpoint": token_endpoint,
    }
    return payload


@dataclass(frozen=True)
class CompleteAuthorizationResult:
    credential: McpCredentialRecord


async def complete_authorization(
    *,
    server: McpServerRecord,
    credential_scope: CredentialScope,
    user_id: str | None,
    code: str,
    state: str,
    redirect_uri: str,
    background_safe: bool = False,
    client: httpx.AsyncClient | None = None,
    session: AsyncSession | None = None,
) -> CompleteAuthorizationResult:
    """Consume the OAuth state, exchange the code, and persist the credential."""
    if not isinstance(code, str) or not code:
        raise _redacted("Authorization code must be a non-empty string")
    if not isinstance(state, str) or not state:
        raise _redacted("OAuth state must be a non-empty string")
    if credential_scope == "tenant" and user_id is not None:
        raise _redacted("Tenant-scoped MCP OAuth flows must not bind a user_id")
    if credential_scope == "user" and (not isinstance(user_id, str) or user_id != user_id.strip() or not user_id):
        raise _redacted("User-scoped MCP OAuth flows require a non-empty user_id")

    async def run(active_session: AsyncSession) -> tuple[McpCredentialRecord, OAuthToken, bool]:
        consumed = await _consume_state(
            active_session,
            server_id=server.id,
            credential_scope=credential_scope,
            user_id=user_id,
            state=state,
            redirect_uri=redirect_uri,
        )

        data, headers = _prepare_token_request(consumed=consumed, code=code)
        token_endpoint = await _guarded_url(consumed.token_endpoint, field_name="token_endpoint")

        owns_client = client is None
        http = client or _http_client()
        try:
            try:
                response = await http.post(token_endpoint, data=data, headers=headers)
            except httpx.HTTPError as exc:
                raise _redacted(f"OAuth token exchange request failed: {exc}") from exc
        finally:
            if owns_client:
                await http.aclose()
        if response.status_code != 200:
            raise _redacted(f"OAuth token exchange failed: HTTP {response.status_code}")
        try:
            token = OAuthToken.model_validate_json(response.content)
        except ValueError as exc:
            raise _redacted(f"OAuth token response is invalid: {exc}") from exc

        payload = _credential_payload_from_token(
            token=token,
            client_info=consumed.client_info,
            authorization_server=consumed.authorization_server,
            resource=consumed.resource,
            token_endpoint=consumed.token_endpoint,
        )
        # Validate ISO expiry parses before write (defensive: McpService re-parses).
        if "expires_at" in payload["tokens"]:
            parse_oauth_expires_at(payload["tokens"]["expires_at"])

        resolved_background_safe = True if credential_scope == "tenant" else bool(background_safe)
        try:
            credential = await McpService.upsert_credential(
                server_id=server.id,
                credential_scope=credential_scope,
                user_id=user_id,
                auth_type="oauth",
                payload=payload,
                background_safe=resolved_background_safe,
                refreshable=bool(token.refresh_token),
                status="active",
                session=active_session,
            )
        except McpServiceError as exc:
            raise _redacted(f"Failed to persist MCP OAuth credential: {exc}") from exc
        return credential, token, resolved_background_safe

    if session is not None:
        credential, token, resolved_background_safe = await run(session)
        await session.commit()
    else:
        async with (await get_database()).async_session_factory() as raw_session:
            active = cast(AsyncSession, raw_session)
            credential, token, resolved_background_safe = await run(active)
            await active.commit()

    logger.info(
        "Completed MCP OAuth authorization flow",
        event="mcp.oauth.completed",
        data={
            "server_id": server.id,
            "credential_scope": credential_scope,
            "refreshable": bool(token.refresh_token),
            "background_safe": resolved_background_safe,
        },
    )
    return CompleteAuthorizationResult(credential=credential)
