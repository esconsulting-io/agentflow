"""Interactive MCP OAuth 2.1 authorization-code flow (server side).

This module owns the operator/user-facing authorization flow for MCP servers
that require OAuth: authorization-server discovery (RFC 9728 + RFC 8414),
client resolution (pre-registered or RFC 7591 dynamic registration), the
PKCE-protected authorization-request start, and the token exchange that
persists a credential through ``McpService``.

It deliberately does NOT cover the runtime ``OAuthClientProvider`` wiring or
token refresh — runtime refresh belongs to ``token_refresh``. Every outbound URL fetched here
(metadata discovery, dynamic registration, token endpoint) is routed through
the same SSRF guard the MCP client uses (``assert_url_fetch_allowed``).

All externally visible error messages are redacted; tokens, authorization
codes, PKCE verifiers, and client secrets are never logged.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import hashlib
import hmac
import secrets
from typing import Any, Literal, cast
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

import httpx
import httpx2
from mcp.client.auth import PKCEParameters
from mcp.client.auth.utils import (
    build_oauth_authorization_server_metadata_discovery_urls,
    build_protected_resource_metadata_discovery_urls,
    extract_resource_metadata_from_www_auth,
    extract_scope_from_www_auth,
)
from mcp.shared.auth import (
    OAuthClientInformationFull,
    OAuthClientMetadata,
    OAuthMetadata,
    OAuthToken,
    ProtectedResourceMetadata,
    TokenEndpointAuthMethod,
)
from mcp.shared.auth_utils import resource_url_from_server_url
from pydantic import AnyUrl, StrictBool
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.config import environment as envvars
from agentflow_core.config.master_key import master_key_bytes
from agentflow_core.credential_binding import secret_associated_data
from agentflow_core.database.connection import get_database, validate_tenant_name
from agentflow_core.database.migration_models import McpCredential, McpRegisteredOauthClient
from agentflow_core.mcp.credentials import (
    McpCredentialRecord,
    decrypt_mcp_credential_payload,
    encrypt_mcp_credential_payload,
)
from agentflow_core.mcp.notifications import McpServiceError
from agentflow_core.mcp.server_updates import OAUTH_FLOW_FAILURE_CLIENT_SETUP_CHANGED
from agentflow_core.mcp.service import McpService
from agentflow_core.mcp_contract import (
    CredentialScope,
    McpServerRecord,
    parse_oauth_expires_at,
    validate_oauth_scopes_string,
)
from agentflow_core.oauth.flow_states import (
    complete_consumed_flow,
    fail_pending_flow,
    load_flow_state,
    new_flow_state,
    required,
    state_hash,
)
from agentflow_core.oauth.protocol import (
    OAuthClient,
    OAuthOriginError,
    build_authorization_url,
    oauth_http_client,
    provider_oauth_error,
    safe_oauth_error_code,
    validate_issuer,
    validate_url_in_origin_allowlist,
)
from agentflow_core.oauth.state import derive_signing_key, sign_state, verify_state
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import redact_text
from agentflow_core.security.url_safety import UnsafeUrlError, assert_url_fetch_allowed
from agentflow_core.utils.async_tasks import bounded_gather
from agentflow_core.utils.datetime_utils import utc_now_aware

logger = get_logger()

OAUTH_STATE_TTL_SECONDS = 10 * 60
_STATE_INSERT_ATTEMPTS = 3
_HTTP_TIMEOUT_SECONDS = 15.0
_CLIENT_NAME = "AgentFlow"
_TOKEN_AUTH_PREFERENCE: tuple[TokenEndpointAuthMethod, ...] = ("client_secret_basic", "client_secret_post", "none")


def _oauth_state_signing_key(*, tenant: str) -> bytes:
    signing_secret = envvars.MCP_OAUTH_STATE_SIGNING_SECRET.get()
    if signing_secret:
        master_key = signing_secret.encode("utf-8")
    else:
        try:
            encryption_key = master_key_bytes()
        except ValueError:
            raise _redacted("MCP OAuth state signing is not configured") from None
        master_key = hmac.new(
            encryption_key.hex().encode("ascii"),
            b"agentflow:mcp:oauth-state-signing:master:v1",
            hashlib.sha256,
        ).digest()
    return derive_signing_key(master_key, purpose=b"agentflow:mcp:oauth-state-signing:tenant:v1:", tenant=tenant)


def build_direct_callback_state(*, tenant_id: str) -> str:
    """Build an opaque, signed state that can safely select the tenant DB at callback."""
    tenant = validate_tenant_name(tenant_id)
    return sign_state((tenant, secrets.token_urlsafe(32)), key=_oauth_state_signing_key(tenant=tenant))


def tenant_from_direct_callback_state(state: str) -> str | None:
    """Verify direct-callback state before trusting its tenant routing hint."""
    parts = verify_state(
        state, key_for_tenant=lambda tenant: _oauth_state_signing_key(tenant=tenant), component_count=2
    )
    return parts[0] if parts is not None else None


class McpOauthFlowError(ValueError):
    """Raised when the MCP OAuth authorization flow cannot proceed.

    Messages are safe to surface to a 4xx response (already redacted at raise
    sites that interpolate remote diagnostics).
    """


class McpOauthProviderUnavailableError(McpOauthFlowError):
    """The authorization server could not answer the token exchange (unreachable, timed out or a 5xx): retryable."""


def _redacted(message: str) -> McpOauthFlowError:
    return McpOauthFlowError(redact_text(message))


def validate_redirect_uri(redirect_uri: str, *, allowed_origins_raw: str) -> str:
    """Validate an interactive redirect_uri against the configured allowlist.

    The redirect_uri's exact origin must be a member of the operator-configured
    allowlist AND the URI must use https (http is permitted only for localhost).
    An empty allowlist is an operator-configuration error: the flow is disabled
    until origins are configured.

    Raises ``McpOauthFlowError`` (4xx-able) on any violation.
    """
    try:
        return validate_url_in_origin_allowlist(
            redirect_uri,
            allowed_origins_raw=allowed_origins_raw,
            setting_name="MCP_OAUTH_ALLOWED_REDIRECT_ORIGINS",
        )
    except OAuthOriginError as exc:
        if not any(origin.strip() for origin in allowed_origins_raw.split(",")):
            raise McpOauthFlowError(
                "MCP OAuth redirect origins are not configured; set MCP_OAUTH_ALLOWED_REDIRECT_ORIGINS"
            ) from exc
        raise McpOauthFlowError(str(exc)) from exc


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
    return oauth_http_client(timeout_seconds=_HTTP_TIMEOUT_SECONDS)


@dataclass(frozen=True)
class _DiscoveredAuthorizationServer:
    """Resolved authorization-server endpoints for an MCP server."""

    authorization_server: str
    authorization_endpoint: str
    token_endpoint: str
    registration_endpoint: str | None
    token_endpoint_auth_methods_supported: tuple[str, ...]
    scopes_supported: tuple[str, ...]
    grant_types_supported: tuple[str, ...] | None = None
    challenge_scope: str | None = None
    authorization_response_iss_parameter_supported: bool = False
    revocation_endpoint: str | None = None
    client_id_metadata_document_supported: bool = False


@dataclass(frozen=True)
class _ResolvedClient:
    """Resolved OAuth client (pre-registered or dynamically registered)."""

    client_info: OAuthClientInformationFull


class _AuthorizationServerMetadata(OAuthMetadata):
    authorization_response_iss_parameter_supported: StrictBool = False


async def _fetch_oauth_metadata(
    client: httpx.AsyncClient, url: str, *, expected_issuer: str
) -> _AuthorizationServerMetadata | None:
    guarded = await _guarded_url(url, field_name="OAuth metadata endpoint")
    try:
        response = await client.get(guarded, headers={"Accept": "application/json"})
    except httpx.HTTPError as exc:
        raise _redacted(f"OAuth metadata request failed: {exc}") from exc
    if response.status_code != 200:
        return None
    try:
        metadata = _AuthorizationServerMetadata.model_validate_json(response.content)
        raw = response.json()
    except ValueError:
        return None
    try:
        validate_issuer(raw["issuer"], expected=expected_issuer, required=True, context="authorization-server metadata")
    except ValueError as exc:
        raise _redacted(str(exc)) from exc
    return metadata


async def _fetch_protected_resource_metadata(
    client: httpx.AsyncClient, url: str
) -> tuple[ProtectedResourceMetadata, dict[str, Any]] | None:
    guarded = await _guarded_url(url, field_name="protected resource metadata endpoint")
    try:
        response = await client.get(guarded, headers={"Accept": "application/json"})
    except httpx.HTTPError as exc:
        raise _redacted(f"Protected resource metadata request failed: {exc}") from exc
    if response.status_code != 200:
        return None
    try:
        return ProtectedResourceMetadata.model_validate_json(response.content), response.json()
    except ValueError:
        return None


async def _probe_resource_metadata_url(client: httpx.AsyncClient, endpoint_url: str) -> tuple[str | None, str | None]:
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
    # OAuth uses HTTPX 1; MCP 2's challenge parsers accept HTTPX 2 response objects.
    challenge = httpx2.Response(response.status_code, headers=response.headers.multi_items())
    return (
        extract_resource_metadata_from_www_auth(challenge),
        extract_scope_from_www_auth(challenge) if response.status_code == 401 else None,
    )


async def _discover_authorization_server_url(
    client: httpx.AsyncClient, server: McpServerRecord
) -> tuple[str, str | None]:
    """Resolve the authorization-server issuer URL for ``server``."""
    if server.oauth_issuer is not None:
        return server.oauth_issuer, None

    www_auth_url, challenge_scope = await _probe_resource_metadata_url(client, server.endpoint_url)
    discovery_urls = build_protected_resource_metadata_discovery_urls(www_auth_url, server.endpoint_url)
    discovered_resource = None
    for candidate in discovery_urls:
        discovered_resource = await _fetch_protected_resource_metadata(client, candidate)
        if discovered_resource is not None:
            break
    if discovered_resource is None or not discovered_resource[0].authorization_servers:
        raise _redacted(
            "MCP server did not advertise an OAuth authorization server; configure oauth_issuer on the server"
        )
    _, raw_resource = discovered_resource
    if raw_resource["resource"] != server.oauth_resource_indicator:
        raise _redacted("OAuth protected-resource metadata resource does not match the configured MCP resource")
    return raw_resource["authorization_servers"][0], challenge_scope


async def discover_authorization_server(
    server: McpServerRecord,
    *,
    client: httpx.AsyncClient | None = None,
    authorization_server_url: str | None = None,
) -> _DiscoveredAuthorizationServer:
    """Discover the authorization-server endpoints for an MCP server.

    Honors an explicit ``server.oauth_issuer`` and otherwise probes the MCP
    endpoint for an RFC 9728 protected-resource document, then fetches RFC 8414
    authorization-server metadata. SSRF-guards every fetched URL.
    """
    owns_client = client is None
    http = client or _http_client()
    try:
        challenge_scope = None
        if authorization_server_url is None:
            authorization_server_url, challenge_scope = await _discover_authorization_server_url(http, server)
        metadata: _AuthorizationServerMetadata | None = None
        for candidate in build_oauth_authorization_server_metadata_discovery_urls(
            authorization_server_url, server.endpoint_url
        ):
            metadata = await _fetch_oauth_metadata(http, candidate, expected_issuer=authorization_server_url)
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
            authorization_server=authorization_server_url,
            authorization_endpoint=authorization_endpoint,
            token_endpoint=token_endpoint,
            registration_endpoint=registration_endpoint,
            token_endpoint_auth_methods_supported=auth_methods,
            scopes_supported=scopes_supported,
            client_id_metadata_document_supported=metadata.client_id_metadata_document_supported is True,
            challenge_scope=challenge_scope,
            authorization_response_iss_parameter_supported=metadata.authorization_response_iss_parameter_supported,
            revocation_endpoint=(
                await _guarded_url(str(metadata.revocation_endpoint), field_name="revocation_endpoint")
                if metadata.revocation_endpoint is not None
                else None
            ),
            grant_types_supported=(
                tuple(metadata.grant_types_supported) if metadata.grant_types_supported is not None else None
            ),
        )
    finally:
        if owns_client:
            await http.aclose()


def _client_grant_types(discovered: _DiscoveredAuthorizationServer) -> list[str]:
    supported = discovered.grant_types_supported
    if supported is not None and "authorization_code" not in supported:
        raise _redacted("OAuth authorization server does not support authorization_code")
    return (
        ["authorization_code", "refresh_token"]
        if supported is None or "refresh_token" in supported
        else ["authorization_code"]
    )


def select_token_endpoint_auth_method(
    *,
    supported: tuple[str, ...],
    has_secret: bool,
) -> TokenEndpointAuthMethod:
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


CLIENT_METADATA_PATH = "/api/v1/mcp/oauth/client-metadata"


def client_metadata_document(redirect_uri: str) -> OAuthClientInformationFull:
    """Public CIMD document, derived only from the operator-configured callback."""
    parsed = urlsplit(redirect_uri)
    if parsed.scheme != "https":
        raise _redacted("OAuth client metadata documents require an HTTPS callback")
    client_id = urlunsplit((parsed.scheme, parsed.netloc, CLIENT_METADATA_PATH, "", ""))
    return OAuthClientInformationFull.model_validate(
        {
            "client_id": client_id,
            "client_name": _CLIENT_NAME,
            "redirect_uris": [redirect_uri],
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
        }
    )


async def _shared_dynamic_client(
    *,
    server: McpServerRecord,
    discovered: _DiscoveredAuthorizationServer,
    redirect_uri: str,
    client: httpx.AsyncClient,
    session: AsyncSession | None,
) -> _ResolvedClient:
    client_key = hashlib.sha256((discovered.authorization_server + "\0" + redirect_uri).encode()).hexdigest()

    async def resolve(active: AsyncSession) -> _ResolvedClient:
        await active.execute(
            sa.text("SELECT pg_advisory_xact_lock(hashtext(:identity))"),
            {"identity": f"mcp-client-registration:{server.id}:{client_key}"},
        )
        row: Any = (
            await active.execute(
                sa.select(McpRegisteredOauthClient).where(
                    McpRegisteredOauthClient.server_id == server.id,
                    McpRegisteredOauthClient.client_key == client_key,
                )
            )
        ).scalar_one_or_none()
        if row is not None:
            payload = decrypt_mcp_credential_payload(
                row.encrypted_payload,
                associated_data=secret_associated_data("mcp_registration", str(row.server_id), row.client_key),
            )
            if payload is None:
                raise _redacted("Stored MCP OAuth registration payload is missing")
            return _ResolvedClient(client_info=OAuthClientInformationFull.model_validate(payload["client_info"]))
        resolved = await resolve_client(server=server, discovered=discovered, redirect_uri=redirect_uri, client=client)
        active.add(
            McpRegisteredOauthClient(
                server_id=server.id,
                client_key=client_key,
                issuer=discovered.authorization_server,
                redirect_uri=redirect_uri,
                encrypted_payload=encrypt_mcp_credential_payload(
                    {
                        "client_info": resolved.client_info.model_dump(
                            by_alias=True,
                            mode="json",
                            exclude_none=True,
                        )
                    },
                    associated_data=secret_associated_data("mcp_registration", server.id, client_key),
                ),
            )
        )
        await active.flush()
        return resolved

    if session is not None:
        return await resolve(session)
    async with (await get_database()).async_session_factory() as raw_session:
        active = cast(AsyncSession, raw_session)
        result = await resolve(active)
        await active.commit()
        return result


async def invalidate_registered_oauth_client(
    *,
    server_id: str,
    issuer: str,
    redirect_uri: str,
    client_id: str,
    session: AsyncSession,
) -> bool:
    """Discard only the registration rejected by the AS, fencing concurrent replacements."""
    client_key = hashlib.sha256((issuer + "\0" + redirect_uri).encode()).hexdigest()
    await session.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtext(:identity))"),
        {"identity": f"mcp-client-registration:{server_id}:{client_key}"},
    )
    row: Any = (
        await session.execute(
            sa.select(McpRegisteredOauthClient).where(
                McpRegisteredOauthClient.server_id == server_id,
                McpRegisteredOauthClient.client_key == client_key,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        return False
    payload = decrypt_mcp_credential_payload(
        row.encrypted_payload,
        associated_data=secret_associated_data("mcp_registration", str(row.server_id), row.client_key),
    )
    if payload is None:
        raise _redacted("Stored MCP OAuth registration payload is missing")
    if payload["client_info"]["client_id"] == client_id:
        await session.delete(row)
        return True
    return False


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
                redirect_uris=[AnyUrl(redirect_uri)],
                token_endpoint_auth_method=auth_method,
                grant_types=_client_grant_types(discovered),
                response_types=["code"],
                scope=server.oauth_scopes,
            )
        except ValueError as exc:
            raise _redacted(f"Pre-registered OAuth client config is invalid: {exc}") from exc
        return _ResolvedClient(client_info=client_info)

    if discovered.client_id_metadata_document_supported:
        return _ResolvedClient(client_info=client_metadata_document(redirect_uri))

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
            redirect_uris=[AnyUrl(redirect_uri)],
            token_endpoint_auth_method=auth_method,
            grant_types=_client_grant_types(discovered),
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


def _scope_for_flow(*, server: McpServerRecord, discovered: _DiscoveredAuthorizationServer) -> str | None:
    if server.oauth_scopes is not None:
        return server.oauth_scopes
    return discovered.challenge_scope


async def revoke_oauth_credential(
    credential: McpCredentialRecord,
    *,
    client: httpx.AsyncClient | None = None,
    revocation_endpoint: str | None = None,
) -> Literal["revoked", "not_supported", "failed"]:
    """Revoke both token types without exposing token values in diagnostics."""
    if credential.auth_type != "oauth":
        return "not_supported"
    try:
        payload = credential.plaintext_payload()
        if payload is None:
            return "failed"
        endpoint = revocation_endpoint if revocation_endpoint is not None else payload.get("revocation_endpoint")
        if endpoint is None:
            return "not_supported"
        endpoint = await _guarded_url(endpoint, field_name="revocation_endpoint")
        oauth_client = OAuthClient.from_registration(OAuthClientInformationFull.model_validate(payload["client_info"]))
        tokens = payload["tokens"]
        owns_client = client is None
        http = client or _http_client()
        failed = False
        try:
            for hint in ("refresh_token", "access_token"):
                token = tokens.get(hint)
                if token is None:
                    continue
                try:
                    response = await oauth_client.revoke(http, endpoint, token=token, token_type_hint=hint)
                    failed |= response.status_code != 200
                except httpx.HTTPError:
                    failed = True
        finally:
            if owns_client:
                await http.aclose()
        return "failed" if failed else "revoked"
    except (ValueError, KeyError, McpOauthFlowError):
        return "failed"


async def revoke_oauth_credentials(
    server: McpServerRecord, credentials: list[McpCredentialRecord]
) -> Literal["revoked", "not_supported", "failed"]:
    """Discover legacy revocation metadata once per issuer; bound provider concurrency."""
    oauth_credentials = [credential for credential in credentials if credential.auth_type == "oauth"]
    endpoints: dict[str, str | None] = {}
    failed_issuers: set[str] = set()
    for credential in oauth_credentials:
        payload = credential.plaintext_payload()
        if payload is None:
            continue
        issuer = payload.get("authorization_server")
        if "revocation_endpoint" in payload or issuer in endpoints or issuer in failed_issuers:
            continue
        if not isinstance(issuer, str) or not issuer:
            continue
        try:
            discovered = await discover_authorization_server(server, authorization_server_url=issuer)
            endpoints[issuer] = discovered.revocation_endpoint
        except McpOauthFlowError:
            failed_issuers.add(issuer)

    async def revoke(credential: McpCredentialRecord) -> str:
        payload = credential.plaintext_payload()
        if payload is None:
            return "failed"
        issuer = payload.get("authorization_server")
        if issuer in failed_issuers:
            return "failed"
        return await revoke_oauth_credential(
            credential, revocation_endpoint=endpoints.get(issuer) if isinstance(issuer, str) else None
        )

    outcomes = await bounded_gather(*(revoke(credential) for credential in oauth_credentials), max_concurrent=4)
    if "failed" in outcomes:
        logger.warning(
            "MCP provider token revocation failed", event="mcp.oauth.revocation_failed", data={"server_id": server.id}
        )
        return "failed"
    return "revoked" if "revoked" in outcomes else "not_supported"


_STATE_TTL = timedelta(seconds=OAUTH_STATE_TTL_SECONDS)


def _flow_credential_scope(row: Any) -> CredentialScope:
    # A tenant-wide grant has no member; a member grant always names one (ck_oauth_flow_states_user).
    return "user" if row.user_id is not None else "tenant"


@dataclass(frozen=True)
class StartAuthorizationResult:
    authorization_url: str
    state: str
    expires_at: datetime


def oauth_client_setup_fingerprint(
    *,
    oauth_issuer: str | None,
    oauth_client_id: str | None,
    oauth_scopes: str | None,
    oauth_client_secret_encrypted: str | None,
) -> str:
    """Identify the client configuration a connect flow was started with.

    The digest covers the issuer, client ID, scopes, and stored secret ciphertext.
    A later change to any of them produces a different digest, so a grant built
    from the previous configuration can be rejected before it is stored.
    """
    material = "\x1f".join(
        (
            oauth_issuer or "",
            oauth_client_id or "",
            oauth_scopes or "",
            oauth_client_secret_encrypted or "",
        )
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


async def _client_setup_fingerprint(server: McpServerRecord, session: AsyncSession | None) -> str:
    """Digest the client configuration the caller loaded, including its secret ciphertext."""

    async def read(active: AsyncSession) -> str:
        ciphertext: str | None = None
        if server.has_oauth_client_secret:
            result = await active.execute(
                sa.text("""
                    SELECT oauth_client_secret_encrypted
                    FROM mcp_servers
                    WHERE id = :server_id
                """),
                {"server_id": server.id},
            )
            stored = result.scalar_one_or_none()
            ciphertext = stored if isinstance(stored, str) else None
        return oauth_client_setup_fingerprint(
            oauth_issuer=server.oauth_issuer,
            oauth_client_id=server.oauth_client_id,
            oauth_scopes=server.oauth_scopes,
            oauth_client_secret_encrypted=ciphertext,
        )

    if session is not None:
        return await read(session)
    async with (await get_database()).async_session_factory() as raw_session:
        return await read(cast(AsyncSession, raw_session))


async def start_authorization(
    *,
    server: McpServerRecord,
    credential_scope: CredentialScope,
    user_id: str | None,
    redirect_uri: str,
    completion_url: str,
    direct_callback_tenant: str | None = None,
    requested_scopes: str | None = None,
    client: httpx.AsyncClient | None = None,
    session: AsyncSession | None = None,
) -> StartAuthorizationResult:
    """Begin the authorization-code flow: discover, resolve client, persist state, build URL.

    ``completion_url`` is the app page that receives ``code`` and ``state`` from the callback and completes the
    flow as the authenticated initiating user.
    """
    if server.auth_type != "oauth":
        raise _redacted("This MCP server does not use OAuth")
    if credential_scope != "user" or not isinstance(user_id, str) or user_id != user_id.strip() or not user_id:
        raise _redacted("MCP OAuth authorization must be bound to a user principal")
    if not isinstance(redirect_uri, str) or not redirect_uri:
        raise _redacted("redirect_uri must be a non-empty string")
    if not isinstance(completion_url, str) or not completion_url:
        raise _redacted("completion_url must be a non-empty string")

    client_setup_fingerprint = await _client_setup_fingerprint(server, session)
    owns_client = client is None
    http = client or _http_client()
    try:
        discovered = await discover_authorization_server(server, client=http)
        if server.oauth_client_id is None and not discovered.client_id_metadata_document_supported:
            resolved = await _shared_dynamic_client(
                server=server, discovered=discovered, redirect_uri=redirect_uri, client=http, session=session
            )
        else:
            resolved = await resolve_client(
                server=server, discovered=discovered, redirect_uri=redirect_uri, client=http
            )
    finally:
        if owns_client:
            await http.aclose()

    pkce = PKCEParameters.generate()
    resource = server.oauth_resource_indicator
    scope = _scope_for_flow(server=server, discovered=discovered)
    if requested_scopes is not None:
        requested_scopes = validate_oauth_scopes_string(requested_scopes)
        existing = await McpService.get_runtime_credential(
            server_id=server.id, credential_scope="user", user_id=user_id, session=session
        )
        previous_scope = None
        if existing is not None:
            previous_payload = existing.plaintext_payload()
            if previous_payload is None:
                raise _redacted("MCP OAuth credential payload is missing")
            previous_scope = previous_payload["tokens"].get("scope")
        scope = " ".join(
            sorted(
                {
                    token
                    for value in (scope, previous_scope, requested_scopes)
                    if value is not None
                    for token in value.split()
                }
            )
        )
    client_info_dump = resolved.client_info.model_dump(by_alias=True, mode="json", exclude_none=True)
    state_payload = {
        "code_verifier": pkce.code_verifier,
        "client_info": client_info_dump,
        "token_endpoint": discovered.token_endpoint,
        "authorization_server": discovered.authorization_server,
        "authorization_response_iss_parameter_supported": discovered.authorization_response_iss_parameter_supported,
        "revocation_endpoint": discovered.revocation_endpoint,
        "resource": resource,
        "scopes": scope,
        "grant_types_supported": list(discovered.grant_types_supported)
        if discovered.grant_types_supported is not None
        else None,
        "client_setup_fingerprint": client_setup_fingerprint,
        "completion_url": completion_url,
    }

    now = utc_now_aware()
    expires_at = now + _STATE_TTL

    def authorization_url_for_state(state: str) -> str:
        return build_authorization_url(
            discovered.authorization_endpoint,
            client_id=str(resolved.client_info.client_id),
            redirect_uri=redirect_uri,
            state=state,
            pkce=pkce,
            resource=resource,
            scope=scope,
        )

    async def persist(session: AsyncSession) -> tuple[str, str]:
        for _attempt in range(_STATE_INSERT_ATTEMPTS):
            state = (
                build_direct_callback_state(tenant_id=direct_callback_tenant)
                if direct_callback_tenant is not None
                else secrets.token_urlsafe(48)
            )
            authorization_url = authorization_url_for_state(state)
            session.add(
                new_flow_state(
                    kind="mcp_server",
                    state=state,
                    server_id=server.id,
                    user_id=user_id if credential_scope == "user" else None,
                    redirect_uri=redirect_uri,
                    payload=encrypt_mcp_credential_payload(
                        state_payload,
                        associated_data=secret_associated_data(
                            "mcp_flow", state_hash(state), server.id, user_id if credential_scope == "user" else None
                        ),
                    ),
                    expires_at=expires_at,
                    created_at=now,
                )
            )
            try:
                await session.commit()
                return state, authorization_url
            except IntegrityError:
                await session.rollback()
        raise _redacted("Could not allocate a unique MCP OAuth state")

    if session is not None:
        state, authorization_url = await persist(session)
    else:
        async with (await get_database()).async_session_factory() as raw_session:
            state, authorization_url = await persist(cast(AsyncSession, raw_session))
    return StartAuthorizationResult(
        authorization_url=authorization_url,
        state=state,
        expires_at=expires_at,
    )


@dataclass(frozen=True)
class OauthStateBinding:
    """Non-secret identity of a persisted OAuth state row (for authz gating)."""

    server_id: str
    credential_scope: CredentialScope
    user_id: str | None
    redirect_uri: str
    flow_status: Literal["pending", "completed", "failed"] = "pending"


async def _read_oauth_state_binding(
    *,
    state: str,
    include_consumed: bool,
    session: AsyncSession | None,
) -> OauthStateBinding | None:
    if not isinstance(state, str) or not state:
        return None
    now = utc_now_aware()

    async def fetch(read_session: AsyncSession) -> OauthStateBinding | None:
        row = await load_flow_state(read_session, kind="mcp_server", state=state)
        if row is None or (not include_consumed and row.consumed_at is not None):
            return None
        if row.expires_at <= now:
            if not (
                include_consumed
                and row.consumed_at is not None
                and row.flow_status == "pending"
                and row.credential_grant_id is not None
            ):
                return None
            current_pending = await read_session.scalar(
                sa.select(
                    sa.exists().where(
                        McpCredential.server_id == row.server_id,
                        McpCredential.user_id == row.user_id,
                        McpCredential.credential_scope == "user",
                        McpCredential.auth_type == "oauth",
                        McpCredential.oauth_grant_id == row.credential_grant_id,
                        McpCredential.status == "pending_projection",
                    )
                )
            )
            if not current_pending:
                return None
        return OauthStateBinding(
            server_id=str(row.server_id),
            credential_scope=_flow_credential_scope(row),
            user_id=row.user_id,
            redirect_uri=required(row.redirect_uri, "redirect_uri"),
            flow_status=cast(Literal["pending", "completed", "failed"], row.flow_status),
        )

    if session is not None:
        return await fetch(session)
    async with (await get_database()).async_session_factory() as raw_session:
        return await fetch(cast(AsyncSession, raw_session))


async def peek_oauth_state(*, state: str, session: AsyncSession | None = None) -> OauthStateBinding | None:
    """Return an unconsumed, unexpired flow binding for exchange authorization."""
    return await _read_oauth_state_binding(state=state, include_consumed=False, session=session)


async def peek_oauth_completion_url(*, state: str, session: AsyncSession | None = None) -> str | None:
    """Return the app completion URL of an unconsumed, unexpired flow."""
    if not isinstance(state, str) or not state:
        return None
    now = utc_now_aware()
    if session is not None:
        row = await load_flow_state(session, kind="mcp_server", state=state)
    else:
        async with (await get_database()).async_session_factory() as raw_session:
            row = await load_flow_state(cast(AsyncSession, raw_session), kind="mcp_server", state=state)
    if row is None or row.expires_at <= now or row.consumed_at is not None:
        return None
    payload = decrypt_mcp_credential_payload(
        row.payload,
        associated_data=secret_associated_data("mcp_flow", row.state_hash, str(row.server_id), row.user_id),
    )
    if not isinstance(payload, dict):
        raise _redacted("MCP OAuth state payload is malformed")
    completion_url = payload.get("completion_url")
    if not isinstance(completion_url, str) or not completion_url:
        return None
    return completion_url


async def validate_authorization_response_issuer(
    *, state: str, issuer: str | None, session: AsyncSession | None = None
) -> None:
    """Bind a callback issuer to the encrypted flow before handing its code to the app.

    A caller's ``session`` joins its transaction, and the caller commits; without one the binding commits here.
    """

    async def bind(active: AsyncSession) -> None:
        row = await load_flow_state(active, kind="mcp_server", state=state, for_update=True)
        if row is None or row.consumed_at is not None or row.expires_at <= utc_now_aware():
            raise _redacted("Invalid or expired MCP OAuth state")
        payload = decrypt_mcp_credential_payload(
            row.payload,
            associated_data=secret_associated_data("mcp_flow", row.state_hash, str(row.server_id), row.user_id),
        )
        if not isinstance(payload, dict):
            raise _redacted("MCP OAuth state payload is malformed")
        expected = payload.get("authorization_server")
        try:
            validate_issuer(
                issuer,
                expected=expected,
                required=payload.get("authorization_response_iss_parameter_supported") is True,
            )
        except ValueError as exc:
            raise _redacted(str(exc)) from exc
        payload["issuer_validated"] = True
        row.payload = encrypt_mcp_credential_payload(
            payload,
            associated_data=secret_associated_data("mcp_flow", row.state_hash, str(row.server_id), row.user_id),
        )

    if session is not None:
        await bind(session)
        return
    async with (await get_database()).async_session_factory() as raw_session:
        owned = cast(AsyncSession, raw_session)
        await bind(owned)
        await owned.commit()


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
    state_row: Any
    client_setup_fingerprint: str
    grant_types_supported: list[str] | None = None
    revocation_endpoint: str | None = None


async def _consume_state(
    session: AsyncSession,
    *,
    server_id: str,
    credential_scope: CredentialScope,
    user_id: str | None,
    state: str,
    redirect_uri: str,
) -> _ConsumedState:
    now = utc_now_aware()
    row = await load_flow_state(session, kind="mcp_server", state=state, for_update=True)
    if (
        row is None
        or str(row.server_id) != server_id
        or _flow_credential_scope(row) != credential_scope
        or row.user_id != user_id
        or row.redirect_uri != redirect_uri
        or row.consumed_at is not None
        or row.expires_at <= now
    ):
        raise _redacted("Invalid or expired MCP OAuth state")
    payload = decrypt_mcp_credential_payload(
        row.payload,
        associated_data=secret_associated_data("mcp_flow", row.state_hash, str(row.server_id), row.user_id),
    )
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
    if payload.get("authorization_response_iss_parameter_supported") is True and not payload.get("issuer_validated"):
        raise _redacted("OAuth authorization response issuer has not been validated")
    client_setup_fingerprint = payload.get("client_setup_fingerprint")
    row.consumed_at = now
    # Authorization has ended; the same bounded TTL now covers processing, never a second code claim.
    row.expires_at = now + _STATE_TTL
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
        state_row=row,
        client_setup_fingerprint=(client_setup_fingerprint if isinstance(client_setup_fingerprint, str) else ""),
        grant_types_supported=payload.get("grant_types_supported"),
        revocation_endpoint=payload.get("revocation_endpoint"),
    )


def _credential_payload_from_token(
    *,
    token: OAuthToken,
    client_info: dict[str, Any],
    authorization_server: str | None,
    resource: str | None,
    token_endpoint: str | None,
    grant_types_supported: list[str] | None = None,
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
        "grant_types_supported": grant_types_supported,
    }
    return payload


@dataclass(frozen=True)
class CompleteAuthorizationResult:
    credential: McpCredentialRecord


async def _require_current_authorization_configuration(
    session: AsyncSession, *, server: McpServerRecord, consumed: _ConsumedState
) -> None:
    # Match the administrator's server→credential lock order and retain this fence through the grant commit.
    row = (
        await session.execute(
            sa.text("""
        SELECT auth_type, available, endpoint_url, oauth_resource, oauth_issuer, oauth_client_id,
               oauth_scopes, oauth_client_secret_encrypted
        FROM mcp_servers WHERE id = :id FOR UPDATE
    """),
            {"id": server.id},
        )
    ).first()
    unchanged = (
        row is not None
        and row.auth_type == "oauth"
        and row.available
        and row.endpoint_url == server.endpoint_url
        and oauth_client_setup_fingerprint(
            oauth_issuer=row.oauth_issuer,
            oauth_client_id=row.oauth_client_id,
            oauth_scopes=row.oauth_scopes,
            oauth_client_secret_encrypted=row.oauth_client_secret_encrypted,
        )
        == consumed.client_setup_fingerprint
        and (row.oauth_resource or resource_url_from_server_url(row.endpoint_url)) == consumed.resource
    )
    if not unchanged:
        consumed.state_row.flow_status = "failed"
        consumed.state_row.failure_reason = OAUTH_FLOW_FAILURE_CLIENT_SETUP_CHANGED
        await session.commit()
        raise McpOauthFlowError("MCP OAuth server configuration changed before the grant was accepted")


def _consumed_credential_payload(token: OAuthToken, consumed: _ConsumedState) -> dict[str, Any]:
    """Build the credential payload for a token exchanged under a consumed OAuth state."""
    payload = _credential_payload_from_token(
        token=token,
        client_info=consumed.client_info,
        authorization_server=consumed.authorization_server,
        resource=consumed.resource,
        token_endpoint=consumed.token_endpoint,
        grant_types_supported=consumed.grant_types_supported,
    )
    if token.scope is None and consumed.scopes is not None:
        # RFC 6749 section 5.1: omitted token scope retains the requested grant.
        payload["tokens"]["scope"] = consumed.scopes
    payload["revocation_endpoint"] = consumed.revocation_endpoint
    # Validate ISO expiry parses before write (defensive: McpService re-parses).
    if "expires_at" in payload["tokens"]:
        parse_oauth_expires_at(payload["tokens"]["expires_at"])
    return payload


async def exchange_authorization_pending_completion(
    *,
    server: McpServerRecord,
    credential_scope: CredentialScope,
    user_id: str | None,
    code: str,
    state: str,
    redirect_uri: str,
    client: httpx.AsyncClient | None = None,
    session: AsyncSession | None = None,
) -> CompleteAuthorizationResult:
    """Consume the OAuth state, exchange the code, and persist the credential."""
    if server.auth_type != "oauth":
        raise _redacted("This MCP server does not use OAuth")
    if credential_scope != "user":
        raise _redacted("MCP OAuth authorization must be bound to a user principal")
    if not isinstance(code, str) or not code:
        raise _redacted("Authorization code must be a non-empty string")
    if not isinstance(state, str) or not state:
        raise _redacted("OAuth state must be a non-empty string")
    if credential_scope == "user" and (not isinstance(user_id, str) or user_id != user_id.strip() or not user_id):
        raise _redacted("User-scoped MCP OAuth flows require a non-empty user_id")

    async def run(active_session: AsyncSession) -> tuple[McpCredentialRecord, OAuthToken]:
        consumed = await _consume_state(
            active_session,
            server_id=server.id,
            credential_scope=credential_scope,
            user_id=user_id,
            state=state,
            redirect_uri=redirect_uri,
        )
        current_fingerprint = await _client_setup_fingerprint(server, active_session)
        if current_fingerprint != consumed.client_setup_fingerprint:
            consumed.state_row.flow_status = "failed"
            consumed.state_row.failure_reason = OAUTH_FLOW_FAILURE_CLIENT_SETUP_CHANGED
            await active_session.commit()
            raise McpOauthFlowError("MCP OAuth client setup changed before the grant was accepted")

        try:
            oauth_client = OAuthClient.from_registration(
                OAuthClientInformationFull.model_validate(consumed.client_info)
            )
        except ValueError as exc:
            raise _redacted(f"Stored OAuth client info is invalid: {exc}") from exc
        token_endpoint = await _guarded_url(consumed.token_endpoint, field_name="token_endpoint")
        # Claim the one-use state before external I/O. Holding its row lock while waiting for the provider would
        # block an administrator's server update from invalidating pending flows, reversing the final fence order.
        await active_session.commit()

        async def fail_claim(reason: str) -> None:
            # Only this exchange owns the consumed claim; a rejected replay must never fail it.
            consumed.state_row.flow_status = "failed"
            consumed.state_row.failure_reason = reason
            consumed.state_row.expires_at = utc_now_aware() + _STATE_TTL
            await active_session.commit()

        owns_client = client is None
        http = client or _http_client()
        try:
            try:
                response = await oauth_client.exchange_code(
                    http,
                    token_endpoint,
                    code=code,
                    redirect_uri=consumed.redirect_uri,
                    code_verifier=consumed.code_verifier,
                    resource=consumed.resource,
                )
            except httpx.HTTPError as exc:
                await fail_claim("token_exchange_failed")
                message = redact_text(f"OAuth token exchange request failed: {exc}")
                if isinstance(exc, httpx.TransportError):
                    raise McpOauthProviderUnavailableError(message) from exc
                raise McpOauthFlowError(message) from exc
        finally:
            if owns_client:
                await http.aclose()
        if response.status_code != 200:
            if safe_oauth_error_code(response) == "invalid_client" and consumed.authorization_server is not None:
                await invalidate_registered_oauth_client(
                    server_id=server.id,
                    issuer=consumed.authorization_server,
                    redirect_uri=consumed.redirect_uri,
                    client_id=consumed.client_info["client_id"],
                    session=active_session,
                )
            await fail_claim(safe_oauth_error_code(response) or "token_exchange_failed")
            message = redact_text(
                f"OAuth token exchange failed: HTTP {response.status_code}: {provider_oauth_error(response)}"
            )
            if response.status_code >= 500:
                raise McpOauthProviderUnavailableError(message)
            raise McpOauthFlowError(message)
        try:
            token = OAuthToken.model_validate_json(response.content)
        except ValueError as exc:
            await fail_claim("invalid_token_response")
            raise _redacted(f"OAuth token response is invalid: {exc}") from exc

        await _require_current_authorization_configuration(active_session, server=server, consumed=consumed)
        payload = _consumed_credential_payload(token, consumed)

        try:
            credential = await McpService.upsert_credential(
                server_id=server.id,
                credential_scope=credential_scope,
                user_id=user_id,
                auth_type="oauth",
                payload=payload,
                background_safe=False,
                refreshable=bool(token.refresh_token)
                and (consumed.grant_types_supported is None or "refresh_token" in consumed.grant_types_supported),
                status="pending_projection",
                session=active_session,
            )
        except McpServiceError as exc:
            raise _redacted(f"Failed to persist MCP OAuth credential: {exc}") from exc
        if credential.oauth_grant_id is None:
            raise _redacted("Persisted OAuth credential has no grant identity")
        consumed.state_row.credential_grant_id = UUID(credential.oauth_grant_id)
        await active_session.execute(
            sa.text(
                "UPDATE integration_action_requests SET credential_grant_id = CAST(:grant_id AS uuid) "
                "WHERE action_flow_id = :flow_id AND user_id = :user_id "
                "AND resolved_at IS NULL AND dismissed_at IS NULL"
            ),
            {"grant_id": credential.oauth_grant_id, "flow_id": state, "user_id": user_id},
        )
        return credential, token

    if session is not None:
        credential, token = await run(session)
        await session.commit()
    else:
        async with (await get_database()).async_session_factory() as raw_session:
            active = cast(AsyncSession, raw_session)
            credential, token = await run(active)
            await active.commit()

    logger.info(
        "Completed MCP OAuth authorization flow",
        event="mcp.oauth.completed",
        data={
            "server_id": server.id,
            "credential_scope": credential_scope,
            "refreshable": credential.refreshable,
            "background_safe": False,
        },
    )
    return CompleteAuthorizationResult(credential=credential)


async def get_oauth_flow_status(*, state: str, session: AsyncSession | None = None) -> OauthStateBinding | None:
    """Read a flow binding including terminal rows for owner-authenticated polling."""
    return await _read_oauth_state_binding(state=state, include_consumed=True, session=session)


async def mark_oauth_flow_failed(
    *,
    state: str,
    reason: str,
    only_unconsumed: bool = False,
    session: AsyncSession | None = None,
) -> None:
    """Mark a pending direct-callback flow failed without exposing provider diagnostics."""
    safe_reason = reason if reason in {"provider_denied", "exchange_failed", "invalid_callback"} else "exchange_failed"

    async def mark(write_session: AsyncSession) -> None:
        await fail_pending_flow(
            write_session,
            kind="mcp_server",
            state=state,
            reason=safe_reason,
            now=utc_now_aware(),
            keep_for=_STATE_TTL,
            only_unconsumed=only_unconsumed,
        )

    if session is not None:
        await mark(session)
        return
    async with (await get_database()).async_session_factory() as raw_session:
        active = cast(AsyncSession, raw_session)
        await mark(active)
        await active.commit()


async def mark_oauth_flow_completed(*, state: str, session: AsyncSession | None = None) -> None:
    """Mark a consumed direct flow complete after its user tool projection is stored."""

    async def mark(write_session: AsyncSession) -> None:
        changed = await complete_consumed_flow(
            write_session, kind="mcp_server", state=state, now=utc_now_aware(), keep_for=_STATE_TTL
        )
        if changed != 1:
            raise McpOauthFlowError("MCP OAuth flow changed before completion")

    if session is not None:
        await mark(session)
        return
    async with (await get_database()).async_session_factory() as raw_session:
        active = cast(AsyncSession, raw_session)
        await mark(active)
        await active.commit()
