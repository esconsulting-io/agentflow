"""Single-flight MCP OAuth token refresh.

AgentFlow runs many workers/processes per tenant sharing one credential row.
The MCP SDK's ``OAuthClientProvider`` refreshes in-request without cross-process
coordination, which races on rotating refresh tokens — a lost race invalidates
the grant for the whole tenant. So we refresh OURSELVES, under a distributed
single-flight lock, and keep the existing Bearer-header injection.

The refresh POST reuses the stored ``token_endpoint`` from the credential
payload (persisted at exchange time) and the stored ``client_info`` for
token-endpoint client authentication, so no metadata re-discovery is needed.
Every outbound URL is SSRF-guarded exactly like the authorization flow.

All externally visible error messages are redaction-safe; tokens, refresh
tokens, and client secrets are never logged.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta, timezone
from typing import Any
import uuid

import httpx
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from sqlalchemy.ext.asyncio import AsyncSession

from framework.database.connection import get_current_tenant
from framework.knowledge.sources.url_safety import UnsafeUrlError, assert_url_fetch_allowed
from framework.logging.enhanced_logger import get_logger
from framework.mcp.credentials import McpCredentialRecord
from framework.mcp.models import McpServerRecord, parse_oauth_expires_at
from framework.mcp.oauth_flow import McpOauthFlowError, apply_client_authentication, discover_authorization_server
from framework.mcp.service import McpService, McpServiceError
from framework.security.redaction import redact_text
from framework.utils.datetime_utils import utc_now_aware, utc_now_naive

logger = get_logger()

# Lock TTL covers a single token-endpoint round trip plus DB write. Kept short so
# a crashed holder doesn't block a legitimate refresh for long.
_REFRESH_LOCK_TTL_SECONDS = 30.0
_HTTP_TIMEOUT_SECONDS = 15.0
_DEFAULT_SKEW_SECONDS = 60

# Per-process fallback locks keyed identically to the Redis key, used when Redis
# is unavailable. Degraded (single-process only) but safe for local dev.
_local_locks: dict[str, asyncio.Lock] = {}


class McpReauthRequiredError(RuntimeError):
    """Raised when an MCP OAuth credential is dead and a human must re-authorize.

    Carries the scope so the caller can tell the user who must act. The message
    is redaction-safe and scope-aware.
    """

    def __init__(self, *, server_id: str, server_name: str, credential_scope: str) -> None:
        self.server_id = server_id
        self.server_name = server_name
        self.credential_scope = credential_scope
        action = "re-authorize" if credential_scope == "user" else "a tenant admin must re-authorize"
        super().__init__(
            f"MCP server '{server_name}' requires OAuth re-authorization; {action} the connection to continue"
        )


class McpTokenRefreshError(RuntimeError):
    """Raised on a transient (retryable-by-human-retry, non-definitive) refresh failure.

    Network errors and token-endpoint 5xx responses raise this WITHOUT changing
    the credential status. Messages are redaction-safe.
    """


def oauth_token_needs_refresh(
    credential: McpCredentialRecord,
    *,
    skew_seconds: int = _DEFAULT_SKEW_SECONDS,
) -> bool:
    """Return True when an oauth credential's access token is at/near expiry.

    ``token_expires_at`` is a naive UTC datetime mirroring ``tokens.expires_at``.
    A credential without a recorded expiry is used as-is (tokens that never
    expire), so this returns False for them.
    """
    expires_at = credential.token_expires_at
    if expires_at is None:
        return False
    if expires_at.tzinfo is not None:
        expires_at = expires_at.astimezone(timezone.utc).replace(tzinfo=None)
    threshold = utc_now_naive() + timedelta(seconds=skew_seconds)
    return expires_at <= threshold


def _refresh_lock_key(credential: McpCredentialRecord) -> str:
    tenant = get_current_tenant() or "_"
    return f"agentflow_mcp_token_refresh:{tenant}:{credential.id}"


async def _get_redis() -> Any | None:
    from framework.utils.redis_pool import get_shared_redis

    return await get_shared_redis()


def _stored_client_info(payload: dict[str, Any]) -> OAuthClientInformationFull | None:
    raw = payload.get("client_info")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise McpTokenRefreshError("MCP OAuth credential client_info is malformed")
    try:
        return OAuthClientInformationFull.model_validate(raw)
    except ValueError as exc:
        raise McpTokenRefreshError(redact_text(f"Stored OAuth client info is invalid: {exc}")) from exc


async def _guarded_token_endpoint(url: Any) -> str:
    if not isinstance(url, str) or not url:
        raise McpTokenRefreshError("MCP OAuth credential is missing a token_endpoint for refresh")
    try:
        return await assert_url_fetch_allowed(url)
    except UnsafeUrlError as exc:
        raise McpTokenRefreshError(redact_text(f"token_endpoint is not an allowed URL: {exc}")) from exc


def _expires_beyond_skew(credential: McpCredentialRecord, *, skew_seconds: int) -> bool:
    return not oauth_token_needs_refresh(credential, skew_seconds=skew_seconds)


def _is_definitive_invalid_grant(response: httpx.Response) -> bool:
    """True for an invalid_grant-class rejection that means the grant is dead.

    HTTP 401 from the token endpoint, or HTTP 400 with ``error=invalid_grant``.
    Other 4xx (e.g. invalid_client config error) and all 5xx are transient.
    """
    if response.status_code == 401:
        return True
    if response.status_code == 400:
        try:
            body = response.json()
        except ValueError:
            return False
        return isinstance(body, dict) and body.get("error") == "invalid_grant"
    return False


def _safe_oauth_error_code(response: httpx.Response) -> str:
    """Expose only known protocol codes, never provider text or credential material."""
    try:
        body = response.json()
    except ValueError:
        return "unrecognized"
    code = body.get("error") if isinstance(body, dict) else None
    # Do not log error_description, error_uri, headers, or an arbitrary error
    # string: providers can echo tokens in any of those fields.
    if isinstance(code, str) and code in {
        "invalid_request",
        "invalid_client",
        "invalid_grant",
        "unauthorized_client",
        "unsupported_grant_type",
        "invalid_scope",
        "invalid_target",
        "server_error",
        "temporarily_unavailable",
    }:
        return code
    return "unrecognized"


def _next_payload_from_refresh(
    *,
    token: OAuthToken,
    previous_payload: dict[str, Any],
) -> dict[str, Any]:
    """Build the persisted payload from a refresh response, preserving stored fields."""
    previous_tokens = previous_payload.get("tokens")
    previous_refresh = previous_tokens.get("refresh_token") if isinstance(previous_tokens, dict) else None

    tokens: dict[str, Any] = {
        "access_token": token.access_token,
        "token_type": "Bearer",
    }
    # Refresh-token rotation: a returned refresh_token replaces the old one;
    # an omitted one means the old token stays valid (RFC 6749 §6).
    refresh_token = token.refresh_token or previous_refresh
    if refresh_token:
        tokens["refresh_token"] = refresh_token
    if token.scope:
        tokens["scope"] = token.scope
    elif isinstance(previous_tokens, dict) and previous_tokens.get("scope"):
        tokens["scope"] = previous_tokens["scope"]
    if token.expires_in is not None:
        expires_at = utc_now_aware() + timedelta(seconds=int(token.expires_in))
        tokens["expires_at"] = expires_at.isoformat()

    payload: dict[str, Any] = {
        "tokens": tokens,
        "client_info": previous_payload.get("client_info"),
        "authorization_server": previous_payload.get("authorization_server"),
        "resource": previous_payload.get("resource"),
        "token_endpoint": previous_payload.get("token_endpoint"),
    }
    if "grant_types_supported" in previous_payload:
        payload["grant_types_supported"] = previous_payload["grant_types_supported"]
    if "expires_at" in tokens:
        # Defensive: McpService re-parses, but fail here with a clearer error.
        parse_oauth_expires_at(tokens["expires_at"])
    return payload


async def _read_credential(
    *,
    server: McpServerRecord,
    credential: McpCredentialRecord,
    session: AsyncSession | None,
) -> McpCredentialRecord | None:
    return await McpService.get_runtime_credential(
        server_id=server.id,
        credential_scope=credential.credential_scope,
        user_id=credential.user_id,
        session=session,
    )


async def _perform_refresh(
    *,
    server: McpServerRecord,
    credential: McpCredentialRecord,
    reason: str,
    skew_seconds: int,
    session: AsyncSession | None,
    http: httpx.AsyncClient | None,
) -> McpCredentialRecord:
    """Re-read, short-circuit, POST the refresh grant, and persist — inside the lock."""
    # Re-read: another worker may have already refreshed while we waited.
    current = await _read_credential(server=server, credential=credential, session=session)
    if current is None:
        raise McpTokenRefreshError(f"MCP credential for server '{server.name}' was removed before refresh")
    if current.status == "needs_reauth":
        raise McpReauthRequiredError(
            server_id=server.id, server_name=server.name, credential_scope=current.credential_scope
        )
    if current.status != "active" or current.auth_type != "oauth":
        raise McpTokenRefreshError(f"MCP credential for server '{server.name}' is not a refreshable oauth credential")
    if _expires_beyond_skew(current, skew_seconds=skew_seconds):
        return current

    payload = current.plaintext_payload()
    if not isinstance(payload, dict):
        raise McpTokenRefreshError("MCP OAuth credential payload is malformed")
    # Legacy grants predate the capability snapshot. Resolve once under the
    # same single-flight lock, then fence the write against reconnect/rotation.
    if current.refreshable and "grant_types_supported" not in payload:
        issuer = payload.get("authorization_server")
        if isinstance(issuer, str) and issuer:
            try:
                async with asyncio.timeout(5):
                    discovered = await discover_authorization_server(
                        server, authorization_server_url=issuer, client=http
                    )
            except (McpOauthFlowError, TimeoutError):
                # A metadata outage is not evidence that an existing refresh
                # grant is unusable. Preserve the old refresh path and retry
                # discovery at the next expiry rather than persist a guess.
                logger.warning(
                    "OAuth refresh capability discovery unavailable",
                    event="mcp.oauth.capability_unavailable",
                    data={"server_id": server.id},
                )
            else:
                grants = discovered.grant_types_supported
                payload["grant_types_supported"] = list(grants) if grants is not None else None
                refreshed_capability = current.refreshable and (grants is None or "refresh_token" in grants)
                updated = await McpService.update_credential(
                    server_id=server.id,
                    credential_id=current.id,
                    auth_type="oauth",
                    payload=payload,
                    status="active",
                    background_safe=current.background_safe,
                    refreshable=refreshed_capability,
                    expected_oauth_grant_id=current.oauth_grant_id,
                    session=session,
                )
                if updated is None:
                    raise McpTokenRefreshError("OAuth credential changed while its capabilities were resolving")
                current = updated
    grants = payload.get("grant_types_supported")
    if not current.refreshable or (grants is not None and "refresh_token" not in grants):
        if not oauth_token_needs_refresh(current, skew_seconds=0):
            return current
        if not await _mark_needs_reauth(server=server, credential=current, session=session):
            raise McpTokenRefreshError("OAuth credential changed while its token was expiring")
        raise McpReauthRequiredError(
            server_id=server.id, server_name=server.name, credential_scope=current.credential_scope
        )
    tokens = payload.get("tokens")
    refresh_token = tokens.get("refresh_token") if isinstance(tokens, dict) else None
    if not isinstance(refresh_token, str) or not refresh_token:
        raise McpTokenRefreshError(f"MCP credential for server '{server.name}' has no refresh_token to refresh")

    token_endpoint = await _guarded_token_endpoint(payload.get("token_endpoint"))
    client_info = _stored_client_info(payload)

    data: dict[str, str] = {"grant_type": "refresh_token", "refresh_token": refresh_token}
    if client_info is not None and client_info.client_id:
        data["client_id"] = str(client_info.client_id)
    resource = payload.get("resource")
    if isinstance(resource, str) and resource:
        data["resource"] = resource
    headers = {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}
    if client_info is not None:
        apply_client_authentication(client_info=client_info, data=data, headers=headers)

    owns_client = http is None
    client = http or httpx.AsyncClient(follow_redirects=False, timeout=httpx.Timeout(_HTTP_TIMEOUT_SECONDS))
    try:
        try:
            response = await client.post(token_endpoint, data=data, headers=headers)
        except httpx.HTTPError as exc:
            raise McpTokenRefreshError(redact_text(f"OAuth token refresh request failed: {exc}")) from exc
    finally:
        if owns_client:
            await client.aclose()

    if response.status_code != 200:
        oauth_error = _safe_oauth_error_code(response)
        logger.warning(
            "MCP OAuth token endpoint rejected refresh",
            event="mcp.oauth.refresh_rejected",
            data={
                "server_id": server.id,
                "credential_scope": current.credential_scope,
                "http_status": response.status_code,
                "oauth_error": oauth_error,
                "reason": reason,
            },
        )
        if _is_definitive_invalid_grant(response):
            marked = await _mark_needs_reauth(server=server, credential=current, session=session)
            if not marked:
                raise McpTokenRefreshError("OAuth credential changed while its token was refreshing")
            raise McpReauthRequiredError(
                server_id=server.id, server_name=server.name, credential_scope=current.credential_scope
            )
        raise McpTokenRefreshError(
            f"OAuth token refresh failed: HTTP {response.status_code} (oauth_error={oauth_error})"
        )

    try:
        token = OAuthToken.model_validate_json(response.content)
    except ValueError as exc:
        raise McpTokenRefreshError(redact_text(f"OAuth token refresh response is invalid: {exc}")) from exc

    next_payload = _next_payload_from_refresh(token=token, previous_payload=payload)
    try:
        refreshed = await McpService.update_credential(
            server_id=server.id,
            credential_id=current.id,
            auth_type="oauth",
            payload=next_payload,
            status="active",
            background_safe=current.background_safe,
            refreshable=True,
            expected_oauth_grant_id=current.oauth_grant_id,
            session=session,
        )
        if refreshed is None:
            raise McpServiceError("OAuth credential changed while its token was refreshing")
    except McpServiceError as exc:
        raise McpTokenRefreshError(redact_text(f"Failed to persist refreshed MCP OAuth credential: {exc}")) from exc

    logger.info(
        "Refreshed MCP OAuth credential",
        event="mcp.oauth.refreshed",
        data={
            "server_id": server.id,
            "credential_scope": current.credential_scope,
            "rotated_refresh_token": bool(token.refresh_token),
            "reason": reason,
        },
    )
    return refreshed


async def _mark_needs_reauth(
    *,
    server: McpServerRecord,
    credential: McpCredentialRecord,
    session: AsyncSession | None,
) -> bool:
    """Flip a credential to ``needs_reauth`` so it can no longer be used at runtime."""
    try:
        if credential.oauth_grant_id is None:
            raise McpServiceError("OAuth credential is missing its grant identity")
        return await McpService.set_oauth_grant_needs_reauth(
            server_id=server.id,
            credential_id=credential.id,
            oauth_grant_id=credential.oauth_grant_id,
            session=session,
        )
    except McpServiceError:
        logger.error(
            "Failed to mark MCP OAuth credential as needs_reauth",
            event="mcp.oauth.needs_reauth_write_failed",
            data={"server_id": server.id, "credential_scope": credential.credential_scope},
            exc_info=True,
        )
        return False


async def refresh_oauth_credential(
    *,
    server: McpServerRecord,
    credential: McpCredentialRecord,
    reason: str,
    session: AsyncSession | None = None,
    skew_seconds: int = _DEFAULT_SKEW_SECONDS,
    http: httpx.AsyncClient | None = None,
) -> McpCredentialRecord:
    """Refresh an oauth credential under a single-flight lock.

    Acquires a distributed lock; inside it re-reads the row (another worker may
    have already refreshed), short-circuits when the re-read token is fresh, then
    POSTs the refresh grant and persists the new payload via ``McpService``.

    Raises ``McpReauthRequiredError`` on a definitive invalid_grant-class
    rejection (after flipping the credential to ``needs_reauth``), and
    ``McpTokenRefreshError`` on transient failures (status left unchanged).
    """
    key = _refresh_lock_key(credential)
    redis_client = await _get_redis()
    if redis_client is not None:
        owner_token = uuid.uuid4().hex
        ttl_ms = max(1, int(round(_REFRESH_LOCK_TTL_SECONDS * 1000)))
        acquired = False
        try:
            acquired = bool(await redis_client.set(key, owner_token, px=ttl_ms, nx=True))
        except Exception as exc:  # noqa: BLE001 — tolerate Redis hiccups; fall back to local lock
            logger.warning(
                "MCP token refresh: Redis lock acquire failed, using per-process lock",
                event="mcp.oauth.refresh_lock_redis_error",
                data={"reason": redact_text(str(exc))},
            )
            redis_client = None
        if redis_client is not None:
            if not acquired:
                # Another holder is refreshing now. Wait for it, then return the
                # row it produced rather than racing a second refresh.
                return await _await_other_refresh(server=server, credential=credential, session=session)
            try:
                return await _perform_refresh(
                    server=server,
                    credential=credential,
                    reason=reason,
                    skew_seconds=skew_seconds,
                    session=session,
                    http=http,
                )
            finally:
                await _release_redis_lock(redis_client, key, owner_token)

    # Redis unavailable: per-process fallback lock (degraded, single-process safe).
    lock = _local_locks.setdefault(key, asyncio.Lock())
    async with lock:
        return await _perform_refresh(
            server=server,
            credential=credential,
            reason=reason,
            skew_seconds=skew_seconds,
            session=session,
            http=http,
        )


async def _await_other_refresh(
    *,
    server: McpServerRecord,
    credential: McpCredentialRecord,
    session: AsyncSession | None,
) -> McpCredentialRecord:
    """Wait briefly for the lock holder to finish, then return the refreshed row.

    Polls the credential row until its token expires beyond the skew window or a
    short budget elapses. Avoids a second concurrent refresh of the same grant.
    """
    deadline = asyncio.get_event_loop().time() + _REFRESH_LOCK_TTL_SECONDS
    while True:
        current = await _read_credential(server=server, credential=credential, session=session)
        if current is None:
            raise McpTokenRefreshError(f"MCP credential for server '{server.name}' was removed during refresh")
        if current.status == "needs_reauth":
            raise McpReauthRequiredError(
                server_id=server.id, server_name=server.name, credential_scope=current.credential_scope
            )
        if _expires_beyond_skew(current, skew_seconds=_DEFAULT_SKEW_SECONDS if current.refreshable else 0):
            return current
        if asyncio.get_event_loop().time() >= deadline:
            # Holder stalled or its lock expired; surface a transient error so the
            # caller can retry (a fresh attempt will re-acquire the lock).
            raise McpTokenRefreshError(f"MCP OAuth refresh for server '{server.name}' did not complete in time")
        await asyncio.sleep(0.1)


async def _release_redis_lock(redis_client: Any, key: str, owner_token: str) -> None:
    """Compare-and-delete release so we only ever drop our own lock."""
    try:
        await redis_client.eval(
            "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end",
            1,
            key,
            owner_token,
        )
    except Exception as exc:  # noqa: BLE001 — release is best-effort; TTL covers a missed delete
        logger.debug(
            "MCP token refresh: Redis lock release failed",
            event="mcp.oauth.refresh_lock_release_error",
            data={"reason": redact_text(str(exc))},
        )


def _reset_local_locks_for_testing() -> None:
    """Drop the per-process fallback lock map. Tests call this between cases."""
    _local_locks.clear()


__all__ = [
    "McpReauthRequiredError",
    "McpTokenRefreshError",
    "oauth_token_needs_refresh",
    "refresh_oauth_credential",
]
