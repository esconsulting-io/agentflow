"""OAuth broker for connection providers with static client configuration.

A member connects an account in three steps:

1. ``start_connection_flow`` records a single-use flow for the signed-in member and returns the provider's
   authorization URL (PKCE S256, server-derived redirect URI). The ``state`` is signed with
   ``CONNECTIONS_OAUTH_STATE_SIGNING_SECRET`` and carries a digest of the initiating member and the exact
   completion URL, so neither can be swapped after the flow starts.
2. The provider redirects to AgentFlow's unauthenticated callback, which only hands ``code`` and ``state`` to the
   completion URL (``framework.oauth.handoff``); it never accepts a grant.
3. ``complete_connection_flow`` runs for the authenticated member. The flow is consumed before the code is
   exchanged and is accepted only when the authenticated member is the one who started it, so a callback opened
   by anyone else cannot complete and a replayed state finds nothing to consume.

Refresh is single-flight per connection (Redis ``SET NX`` lease with a per-process fallback, then a PostgreSQL
advisory lock) and fenced on the row's ``secret_version``; a rotated refresh token replaces the stored one, and
a definitive ``invalid_grant`` marks the connection ``needs_reauth``. Disconnect deletes the row and its
ciphertext, then revokes the grant at the provider (RFC 7009) when the provider supports revocation.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import hashlib
import hmac
import json
import os
import secrets
from typing import Any, Literal
from urllib.parse import urlencode
import uuid

import httpx
from mcp.client.auth import PKCEParameters
from mcp.shared.auth import OAuthToken
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from config.settings import settings
from framework.connections.audit import record_connection_lifecycle_event
from framework.connections.key_provider import EncryptedSecret, get_key_provider
from framework.connections.manifest import ConnectionProviderSpec, TokenRequestFormat, url_is_under_base
from framework.connections.store import (
    ConnectionRecord,
    OAuthTokenSecret,
    decrypt_connection_secret,
    delete_user_connection,
    get_connection,
    held_user_capabilities,
    mark_connection_needs_reauth,
    replace_connection_secret,
    save_user_oauth_connection,
)
from framework.database.connection import get_current_tenant, get_database, validate_tenant_name
from framework.database.migration_models import ConnectionOauthState
from framework.integrations.manifests import CONNECTION_PROVIDERS, IntegrationManifest, get_connection_provider
from framework.logging.enhanced_logger import get_logger
from framework.oauth.protocol import (
    apply_token_endpoint_auth,
    is_definitive_invalid_grant,
    oauth_http_client,
    provider_oauth_error,
    release_redis_lock,
    safe_oauth_error_code,
)
from framework.security.redaction import redact_text
from framework.utils.datetime_utils import utc_now_aware

logger = get_logger()

CONNECTION_OAUTH_STATE_TTL_SECONDS = 10 * 60
REFRESH_SKEW_SECONDS = 60
_REFRESH_LEASE_SECONDS = 30.0
_STATE_PURPOSE = b"agentflow:connections:oauth-state"

_local_refresh_locks: dict[str, asyncio.Lock] = {}

RevocationOutcome = Literal["revoked", "not_supported", "not_attempted", "failed"]


class ConnectionFlowError(ValueError):
    """The authorization flow cannot proceed. Messages are redacted and safe for a 4xx response."""


class ConnectionFlowForbiddenError(ConnectionFlowError):
    """An authenticated principal other than the initiating member tried to complete the flow."""


class ConnectionOAuthNotConfiguredError(RuntimeError):
    """An operator setting or provider client credential the flow needs is not configured."""


class ConnectionReauthRequiredError(RuntimeError):
    """The provider rejected the stored grant; the member must reconnect the account."""

    def __init__(self, record: ConnectionRecord) -> None:
        self.record = record
        super().__init__(f"Connection {record.id} to {record.provider_id!r} must be reconnected")


class ConnectionRefreshError(RuntimeError):
    """A transient refresh failure that leaves the connection's status unchanged."""


def _redacted(message: str) -> ConnectionFlowError:
    return ConnectionFlowError(redact_text(message))


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _signing_key(tenant: str) -> bytes:
    secret = settings.CONNECTIONS_OAUTH_STATE_SIGNING_SECRET
    if not secret:
        raise ConnectionOAuthNotConfiguredError("CONNECTIONS_OAUTH_STATE_SIGNING_SECRET is not configured")
    return hmac.new(
        secret.encode("utf-8"), _STATE_PURPOSE + b":tenant:" + tenant.encode("utf-8"), hashlib.sha256
    ).digest()


def _binding_digest(*, user_id: str, completion_url: str) -> str:
    return _b64(hashlib.sha256(f"{user_id}\x1f{completion_url}".encode()).digest())


def _sign(tenant: str, unsigned: str) -> str:
    return _b64(hmac.new(_signing_key(tenant), unsigned.encode("utf-8"), hashlib.sha256).digest())


def _build_state(*, tenant: str, user_id: str, completion_url: str) -> str:
    unsigned = f"{tenant}.{secrets.token_urlsafe(32)}.{_binding_digest(user_id=user_id, completion_url=completion_url)}"
    return f"{unsigned}.{_sign(tenant, unsigned)}"


@dataclass(frozen=True, slots=True)
class _ParsedState:
    tenant: str
    binding: str


def _parse_state(state: str) -> _ParsedState | None:
    if not isinstance(state, str):
        return None
    parts = state.split(".")
    if len(parts) != 4 or not all(parts):
        return None
    tenant, _nonce, binding, supplied = parts
    try:
        if validate_tenant_name(tenant) != tenant:
            return None
    except ValueError:
        return None
    expected = _sign(tenant, ".".join(parts[:3]))
    if not hmac.compare_digest(supplied, expected):
        return None
    return _ParsedState(tenant=tenant, binding=binding)


def tenant_from_connection_state(state: str) -> str | None:
    """The tenant a signed flow state belongs to, or ``None`` for state this deployment did not sign."""
    parsed = _parse_state(state)
    return parsed.tenant if parsed is not None else None


def _current_tenant() -> str:
    tenant = get_current_tenant()
    if not tenant:
        raise ConnectionFlowError("Connection OAuth flows require a tenant context")
    return tenant


def _state_associated_data(*, tenant: str, state: str, provider_id: str, user_id: str) -> bytes:
    return json.dumps(
        {
            "v": 1,
            "purpose": "connection_oauth_state",
            "tenant": tenant,
            "state": state,
            "provider": provider_id,
            "user": user_id,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _provider(provider_id: str) -> tuple[IntegrationManifest, ConnectionProviderSpec]:
    try:
        manifest = get_connection_provider(provider_id)
    except ValueError as exc:
        raise ConnectionFlowError(str(exc)) from exc
    if manifest.connection is None:
        raise ConnectionFlowError(f"Provider {provider_id!r} has no connection section")
    return manifest, manifest.connection


def _required_env(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise ConnectionOAuthNotConfiguredError(f"OAuth client setting {name} is not configured")
    return value


@dataclass(frozen=True, slots=True)
class _OAuthClient:
    client_id: str
    client_secret: str | None = field(repr=False)
    auth_method: str
    request_format: TokenRequestFormat

    async def post(self, http: httpx.AsyncClient, url: str, data: dict[str, str]) -> httpx.Response:
        """Send an authenticated token, refresh or revocation request in the provider's body format."""
        body = {**data, "client_id": self.client_id}
        headers = {"Accept": "application/json"}
        apply_token_endpoint_auth(
            auth_method=self.auth_method,
            client_id=self.client_id,
            client_secret=self.client_secret,
            data=body,
            headers=headers,
        )
        if self.request_format == "json":
            return await http.post(url, json=body, headers=headers)
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        return await http.post(url, data=body, headers=headers)


def _oauth_client(spec: ConnectionProviderSpec) -> _OAuthClient:
    client = spec.oauth
    return _OAuthClient(
        client_id=_required_env(client.client_id_env),
        client_secret=_required_env(client.client_secret_env) if client.client_secret_env is not None else None,
        auth_method=client.token_endpoint_auth_method,
        request_format=client.token_request_format,
    )


@dataclass(frozen=True, slots=True)
class _TokenRejection:
    error_code: str
    definitive: bool


def _token_rejection(response: httpx.Response, spec: ConnectionProviderSpec) -> _TokenRejection | None:
    """The provider's rejection of a refresh, or ``None`` for a token response.

    Some providers (GitHub) report OAuth errors with HTTP 200, so a 200 body carrying ``error`` is a rejection too.
    A rejection is definitive (the member must reconnect) for ``invalid_grant`` and the manifest's
    ``reauth_error_codes``.
    """
    try:
        payload = response.json()
    except ValueError:
        payload = None
    error = payload.get("error") if isinstance(payload, dict) else None
    if response.status_code == 200 and error is None:
        return None
    if isinstance(error, str) and error in spec.oauth.reauth_error_codes:
        return _TokenRejection(error_code=error, definitive=True)
    return _TokenRejection(
        error_code=safe_oauth_error_code(response),
        definitive=is_definitive_invalid_grant(response) or error == "invalid_grant",
    )


def _requested_capabilities(spec: ConnectionProviderSpec, capabilities: tuple[str, ...]) -> tuple[str, ...]:
    if not isinstance(capabilities, tuple) or not capabilities:
        raise ConnectionFlowError("A connection flow must request at least one capability")
    if len(set(capabilities)) != len(capabilities):
        raise ConnectionFlowError("A connection flow must not request a capability twice")
    for name in capabilities:
        try:
            spec.capability(name)
        except ValueError as exc:
            raise ConnectionFlowError(str(exc)) from exc
    return capabilities


@dataclass(frozen=True, slots=True)
class ConnectionFlowStart:
    authorization_url: str
    flow_id: str
    expires_at: datetime


async def start_connection_flow(
    session: AsyncSession,
    *,
    provider_id: str,
    capabilities: tuple[str, ...],
    user_id: str,
    redirect_uri: str,
    completion_url: str,
) -> ConnectionFlowStart:
    """Record a single-use flow for ``user_id`` and return the provider authorization URL. Commits."""
    if not isinstance(user_id, str) or not user_id or user_id != user_id.strip():
        raise ConnectionFlowError("Connection OAuth flows must be bound to a member")
    manifest, spec = _provider(provider_id)
    if "user" not in spec.ownership:
        raise ConnectionFlowError(f"{manifest.display_name} accounts cannot be connected by members")
    requested = _requested_capabilities(spec, capabilities)
    # Reconnecting asks again for what the member's accounts already hold, so a grant never narrows by accident;
    # completion keeps held capabilities only for the same account and only where the new scopes cover them.
    held = await held_user_capabilities(session, owner_user_id=user_id, provider_id=provider_id)
    scopes = spec.scopes_for(tuple(name for name in spec.capability_names() if name in requested or name in held))
    oauth_client = _oauth_client(spec)
    tenant = _current_tenant()
    state = _build_state(tenant=tenant, user_id=user_id, completion_url=completion_url)
    pkce = PKCEParameters.generate()
    encrypted = get_key_provider().encrypt(
        pkce.code_verifier.encode("utf-8"),
        associated_data=_state_associated_data(tenant=tenant, state=state, provider_id=provider_id, user_id=user_id),
    )
    now = utc_now_aware()
    expires_at = now + timedelta(seconds=CONNECTION_OAUTH_STATE_TTL_SECONDS)
    await session.execute(sa.delete(ConnectionOauthState).where(ConnectionOauthState.expires_at < now))
    session.add(
        ConnectionOauthState(
            state=state,
            provider_id=provider_id,
            user_id=user_id,
            requested_capabilities=list(requested),
            requested_scopes=list(scopes),
            redirect_uri=redirect_uri,
            completion_url=completion_url,
            verifier_ciphertext=encrypted.ciphertext,
            key_id=encrypted.key_id,
            expires_at=expires_at,
            created_at=now,
        )
    )
    await session.commit()
    params: dict[str, str] = {
        "response_type": "code",
        "client_id": oauth_client.client_id,
        "redirect_uri": redirect_uri,
        "state": state,
        "code_challenge": pkce.code_challenge,
        "code_challenge_method": "S256",
        **dict(spec.oauth.authorization_params),
    }
    if spec.oauth.access_model == "oauth_scopes":
        params["scope"] = " ".join(scopes)
    return ConnectionFlowStart(
        authorization_url=f"{spec.oauth.authorization_endpoint}?{urlencode(params)}",
        flow_id=state,
        expires_at=expires_at,
    )


@dataclass(frozen=True, slots=True)
class ConnectionFlowHandoff:
    """What the unauthenticated callback may hand to the app: the flow's provider and its completion URL."""

    provider_id: str
    completion_url: str


async def peek_connection_flow(session: AsyncSession, *, state: str) -> ConnectionFlowHandoff | None:
    """The pending flow ``state`` names, when its signature and member binding verify and it is unconsumed."""
    parsed = _parse_state(state)
    if parsed is None or parsed.tenant != _current_tenant():
        return None
    row: Any = await session.get(ConnectionOauthState, state)
    if row is None or row.consumed_at is not None or row.expires_at <= utc_now_aware():
        return None
    if not hmac.compare_digest(parsed.binding, _binding_digest(user_id=row.user_id, completion_url=row.completion_url)):
        return None
    return ConnectionFlowHandoff(provider_id=row.provider_id, completion_url=row.completion_url)


async def discard_connection_flow(session: AsyncSession, *, state: str) -> None:
    """Consume a pending flow the provider denied or returned without a code. Commits."""
    await session.execute(
        sa.update(ConnectionOauthState)
        .where(ConnectionOauthState.state == state, ConnectionOauthState.consumed_at.is_(None))
        .values(consumed_at=utc_now_aware())
    )
    await session.commit()


@dataclass(frozen=True, slots=True)
class _ConsumedFlow:
    provider_id: str
    user_id: str
    requested_capabilities: tuple[str, ...]
    requested_scopes: tuple[str, ...]
    redirect_uri: str
    code_verifier: str


async def _consume_flow(session: AsyncSession, *, state: str, user_id: str) -> _ConsumedFlow:
    parsed = _parse_state(state)
    tenant = _current_tenant()
    if parsed is None or parsed.tenant != tenant:
        raise ConnectionFlowError("Invalid or expired connection flow")
    row: Any = (
        await session.execute(
            sa.select(ConnectionOauthState).where(ConnectionOauthState.state == state).with_for_update()
        )
    ).scalar_one_or_none()
    if row is None or row.consumed_at is not None or row.expires_at <= utc_now_aware():
        raise ConnectionFlowError("Invalid or expired connection flow")
    if not hmac.compare_digest(parsed.binding, _binding_digest(user_id=row.user_id, completion_url=row.completion_url)):
        raise ConnectionFlowError("Invalid or expired connection flow")
    row.consumed_at = utc_now_aware()
    consumed = _ConsumedFlow(
        provider_id=row.provider_id,
        user_id=row.user_id,
        requested_capabilities=tuple(row.requested_capabilities),
        requested_scopes=tuple(row.requested_scopes),
        redirect_uri=row.redirect_uri,
        code_verifier=get_key_provider()
        .decrypt(
            EncryptedSecret(key_id=row.key_id, ciphertext=row.verifier_ciphertext),
            associated_data=_state_associated_data(
                tenant=tenant, state=state, provider_id=row.provider_id, user_id=row.user_id
            ),
        )
        .decode("utf-8"),
    )
    await session.commit()
    if consumed.user_id != user_id:
        raise ConnectionFlowForbiddenError("Only the member who started this connection can complete it")
    return consumed


def _granted_scopes(token: OAuthToken, *, requested: tuple[str, ...]) -> tuple[str, ...]:
    # RFC 6749 section 5.1: an omitted scope means the requested scope was granted.
    if not token.scope:
        return requested
    granted = tuple(dict.fromkeys(token.scope.split()))
    missing = [scope for scope in requested if scope not in granted]
    if missing:
        raise ConnectionFlowError(f"The provider did not grant the requested scopes: {', '.join(missing)}")
    return granted


def _token_expiry(token: OAuthToken) -> datetime | None:
    if token.expires_in is None:
        return None
    return utc_now_aware() + timedelta(seconds=int(token.expires_in))


def _json_field(payload: Any, path: str) -> str:
    value = payload
    for key in path.split("."):
        if not isinstance(value, dict) or key not in value:
            raise ConnectionFlowError(f"The provider account response has no {path!r} field")
        value = value[key]
    if isinstance(value, bool) or not isinstance(value, str | int) or value == "":
        raise ConnectionFlowError(f"The provider account field {path!r} is not a non-empty string or integer")
    return str(value)


async def _fetch_account_identity(
    http: httpx.AsyncClient, spec: ConnectionProviderSpec, *, access_token: str
) -> tuple[str, str]:
    identity = spec.account_identity
    if not url_is_under_base(identity.url, spec.api_base_urls):
        raise ConnectionFlowError("The provider account identity URL is outside the provider's API origins")
    try:
        response = await http.get(
            identity.url,
            headers={
                "Accept": "application/json",
                **dict(spec.request_headers),
                "Authorization": f"Bearer {access_token}",
            },
        )
    except httpx.HTTPError as exc:
        raise _redacted(f"The provider account request failed: {exc}") from exc
    if response.status_code != 200:
        raise ConnectionFlowError(f"The provider account request failed: HTTP {response.status_code}")
    try:
        payload = response.json()
    except ValueError as exc:
        raise ConnectionFlowError("The provider account response is not JSON") from exc
    return _json_field(payload, identity.id_field), _json_field(payload, identity.label_field)


async def complete_connection_flow(
    session: AsyncSession,
    *,
    state: str,
    code: str,
    user_id: str,
    http: httpx.AsyncClient | None = None,
) -> ConnectionRecord:
    """Exchange ``code`` for the member who started the flow and store the connection. Commits.

    The flow is consumed and committed before any network call, so a failed exchange or a second attempt with the
    same state cannot reuse it.
    """
    if not isinstance(code, str) or not code:
        raise ConnectionFlowError("Authorization code must be a non-empty string")
    consumed = await _consume_flow(session, state=state, user_id=user_id)
    manifest, spec = _provider(consumed.provider_id)
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": consumed.redirect_uri,
        "code_verifier": consumed.code_verifier,
    }
    oauth_client = _oauth_client(spec)
    owns_client = http is None
    client = http or oauth_http_client()
    try:
        try:
            response = await oauth_client.post(client, spec.oauth.token_endpoint, data)
        except httpx.HTTPError as exc:
            raise _redacted(f"OAuth token exchange request failed: {exc}") from exc
        if response.status_code != 200:
            raise _redacted(
                f"OAuth token exchange failed: HTTP {response.status_code}: {provider_oauth_error(response)}"
            )
        try:
            token = OAuthToken.model_validate_json(response.content)
        except ValueError as exc:
            raise _redacted(f"OAuth token response is invalid: {exc}") from exc
        granted_scopes = _granted_scopes(token, requested=consumed.requested_scopes)
        external_account_id, label = await _fetch_account_identity(client, spec, access_token=token.access_token)
    finally:
        if owns_client:
            await client.aclose()
    # A flow authorizes the capabilities it requested, plus, for an account the member reconnects, those the
    # account already held whose scopes this grant still covers; broader scopes never add capabilities.
    granted_capabilities = consumed.requested_capabilities
    retainable = frozenset(
        capability.name for capability in spec.capabilities if set(capability.scopes) <= set(granted_scopes)
    )
    record = await save_user_oauth_connection(
        session,
        provider_id=consumed.provider_id,
        owner_user_id=consumed.user_id,
        external_account_id=external_account_id,
        label=label,
        granted_capabilities=granted_capabilities,
        granted_scopes=granted_scopes,
        secret=OAuthTokenSecret(
            access_token=token.access_token, refresh_token=token.refresh_token, token_type=token.token_type
        ),
        token_expires_at=_token_expiry(token),
        issuer=spec.oauth.issuer,
        retainable_capabilities=retainable,
    )
    await record_connection_lifecycle_event(
        session,
        record=record,
        action="connection.connected",
        before=None,
        after={
            "provider_id": record.provider_id,
            "external_account_id": record.external_account_id,
            "capabilities": list(record.granted_capabilities),
            "scopes": list(record.granted_scopes),
            "offline": record.offline,
        },
    )
    await session.commit()
    logger.info(
        f"Connected a {manifest.display_name} account",
        event="connections.oauth.connected",
        data={
            "provider_id": record.provider_id,
            "connection_id": record.id,
            "offline": record.offline,
            "capabilities": list(record.granted_capabilities),
        },
    )
    return record


def _needs_refresh(record: ConnectionRecord, *, skew_seconds: int) -> bool:
    if record.token_expires_at is None:
        return False
    return record.token_expires_at <= utc_now_aware() + timedelta(seconds=skew_seconds)


async def _get_redis() -> Any | None:
    from framework.utils.redis_pool import get_shared_redis

    return await get_shared_redis()


SessionFactory = Callable[[], Any]


async def _session_factory() -> SessionFactory:
    return (await get_database()).async_session_factory


async def _mark_needs_reauth(session: AsyncSession, *, record: ConnectionRecord, error_code: str) -> bool:
    """Flip ``record`` to ``needs_reauth`` and audit it, unless another writer replaced its secret meanwhile."""
    if not await mark_connection_needs_reauth(
        session, connection_id=record.id, expected_secret_version=record.secret_version, error_code=error_code
    ):
        return False
    await record_connection_lifecycle_event(
        session,
        record=record,
        action="connection.needs_reauth",
        before={"status": record.status},
        after={"status": "needs_reauth", "error_code": error_code},
    )
    return True


async def _refresh_under_lock(
    *, record: ConnectionRecord, force: bool, http: httpx.AsyncClient | None
) -> tuple[ConnectionRecord, OAuthTokenSecret]:
    factory = await _session_factory()
    async with factory() as session:
        await session.execute(
            sa.text("SELECT pg_advisory_xact_lock(hashtext(:identity))"),
            {"identity": f"connections:refresh:{record.id}"},
        )
        current = await get_connection(session, connection_id=record.id)
        if current is None:
            raise ConnectionRefreshError("The connection was removed before it could be refreshed")
        if current.status == "needs_reauth":
            raise ConnectionReauthRequiredError(current)
        if current.status != "active":
            raise ConnectionRefreshError(f"The connection is {current.status} and cannot be refreshed")
        already_refreshed = current.secret_version != record.secret_version
        if (force and already_refreshed) or (
            not force and not _needs_refresh(current, skew_seconds=REFRESH_SKEW_SECONDS)
        ):
            return current, decrypt_connection_secret(current)
        secret = decrypt_connection_secret(current)
        if secret.refresh_token is None:
            if await _mark_needs_reauth(session, record=current, error_code="expired_without_refresh_token"):
                await session.commit()
            raise ConnectionReauthRequiredError(current)
        _manifest, spec = _provider(current.provider_id)
        oauth_client = _oauth_client(spec)
        owns_client = http is None
        client = http or oauth_http_client()
        try:
            try:
                response = await oauth_client.post(
                    client,
                    spec.oauth.token_endpoint,
                    {"grant_type": "refresh_token", "refresh_token": secret.refresh_token},
                )
            except httpx.HTTPError as exc:
                raise ConnectionRefreshError(redact_text(f"OAuth token refresh request failed: {exc}")) from exc
        finally:
            if owns_client:
                await client.aclose()
        rejection = _token_rejection(response, spec)
        if rejection is not None:
            logger.warning(
                "Connection provider rejected a token refresh",
                event="connections.oauth.refresh_rejected",
                data={
                    "provider_id": current.provider_id,
                    "connection_id": current.id,
                    "http_status": response.status_code,
                    "oauth_error": rejection.error_code,
                },
            )
            if rejection.definitive:
                if await _mark_needs_reauth(session, record=current, error_code=rejection.error_code):
                    await session.commit()
                    raise ConnectionReauthRequiredError(current)
                raise ConnectionRefreshError("The connection changed while its token was refreshing")
            raise ConnectionRefreshError(
                f"OAuth token refresh failed: HTTP {response.status_code} ({rejection.error_code})"
            )
        try:
            token = OAuthToken.model_validate_json(response.content)
        except ValueError as exc:
            raise ConnectionRefreshError(redact_text(f"OAuth token refresh response is invalid: {exc}")) from exc
        # RFC 6749 section 6: a returned refresh token replaces the old one; an omitted one stays valid.
        refreshed_secret = OAuthTokenSecret(
            access_token=token.access_token,
            refresh_token=token.refresh_token or secret.refresh_token,
            token_type=token.token_type,
        )
        granted_scopes = tuple(dict.fromkeys(token.scope.split())) if token.scope else current.granted_scopes
        updated = await replace_connection_secret(
            session,
            record=current,
            expected_secret_version=current.secret_version,
            secret=refreshed_secret,
            token_expires_at=_token_expiry(token),
            granted_scopes=granted_scopes,
        )
        if updated is None:
            raise ConnectionRefreshError("The connection changed while its token was refreshing")
        await record_connection_lifecycle_event(
            session,
            record=updated,
            action="connection.refreshed",
            before={"secret_version": current.secret_version},
            after={
                "secret_version": updated.secret_version,
                "rotated_refresh_token": token.refresh_token is not None,
                "forced": force,
                "token_expires_at": updated.token_expires_at,
            },
        )
        await session.commit()
    logger.info(
        "Refreshed a connection token",
        event="connections.oauth.refreshed",
        data={
            "provider_id": updated.provider_id,
            "connection_id": updated.id,
            "rotated_refresh_token": token.refresh_token is not None,
            "forced": force,
        },
    )
    return updated, refreshed_secret


async def _await_other_refresh(record: ConnectionRecord, *, force: bool) -> tuple[ConnectionRecord, OAuthTokenSecret]:
    factory = await _session_factory()
    deadline = asyncio.get_running_loop().time() + _REFRESH_LEASE_SECONDS
    while True:
        async with factory() as session:
            current = await get_connection(session, connection_id=record.id)
        if current is None:
            raise ConnectionRefreshError("The connection was removed while another worker refreshed it")
        if current.status == "needs_reauth":
            raise ConnectionReauthRequiredError(current)
        refreshed = current.secret_version != record.secret_version
        if refreshed or (not force and not _needs_refresh(current, skew_seconds=REFRESH_SKEW_SECONDS)):
            return current, decrypt_connection_secret(current)
        if asyncio.get_running_loop().time() >= deadline:
            raise ConnectionRefreshError("Another worker's refresh of this connection did not finish in time")
        await asyncio.sleep(0.1)


async def fresh_connection_secret(
    record: ConnectionRecord, *, force: bool = False, http: httpx.AsyncClient | None = None
) -> tuple[ConnectionRecord, OAuthTokenSecret]:
    """The connection's current token material, refreshed first when it expires within the skew window.

    ``force`` refreshes even an unexpired token (the provider rejected it), unless another writer has already
    replaced the secret ``record`` holds.
    """
    if record.status == "needs_reauth":
        raise ConnectionReauthRequiredError(record)
    if not force and not _needs_refresh(record, skew_seconds=REFRESH_SKEW_SECONDS):
        return record, decrypt_connection_secret(record)
    key = f"agentflow_connection_refresh:{_current_tenant()}:{record.id}"
    redis_client = await _get_redis()
    if redis_client is not None:
        owner_token = uuid.uuid4().hex
        try:
            acquired = bool(await redis_client.set(key, owner_token, px=int(_REFRESH_LEASE_SECONDS * 1000), nx=True))
        except Exception as exc:  # noqa: BLE001 — Redis outage falls back to the per-process lock below
            logger.warning(
                "Connection refresh: Redis lease failed, using the per-process lock",
                event="connections.oauth.refresh_lock_redis_error",
                data={"reason": redact_text(str(exc))},
            )
        else:
            if not acquired:
                return await _await_other_refresh(record, force=force)
            try:
                return await _refresh_under_lock(record=record, force=force, http=http)
            finally:
                await release_redis_lock(redis_client, key, owner_token)
    async with _local_refresh_locks.setdefault(key, asyncio.Lock()):
        return await _refresh_under_lock(record=record, force=force, http=http)


@dataclass(frozen=True, slots=True)
class DisconnectResult:
    connection: ConnectionRecord
    revocation: RevocationOutcome


async def disconnect_user_connection(
    session: AsyncSession,
    *,
    owner_user_id: str,
    connection_id: str,
    http: httpx.AsyncClient | None = None,
) -> DisconnectResult | None:
    """Delete a member's connection and its ciphertext, then revoke the grant at the provider. Commits.

    The local deletion commits first, so the stored token is gone even when the provider's revocation endpoint is
    unreachable; ``revocation`` reports what the provider did, or ``not_attempted`` when the deployment no longer
    enables the provider.
    """
    deleted = await delete_user_connection(session, owner_user_id=owner_user_id, connection_id=connection_id)
    if deleted is None:
        return None
    # A provider the deployment no longer enables has no client to revoke with; the local deletion still runs.
    manifest = CONNECTION_PROVIDERS.get(deleted.provider_id)
    spec = manifest.connection if manifest is not None else None
    revocation_endpoint = spec.oauth.revocation_endpoint if spec is not None else None
    # Resolve the client before committing, so a missing client setting leaves the connection in place.
    oauth_client = _oauth_client(spec) if spec is not None and revocation_endpoint is not None else None
    secret = decrypt_connection_secret(deleted) if oauth_client is not None else None
    await record_connection_lifecycle_event(
        session,
        record=deleted,
        action="connection.disconnected",
        before={
            "provider_id": deleted.provider_id,
            "external_account_id": deleted.external_account_id,
            "status": deleted.status,
            "capabilities": list(deleted.granted_capabilities),
        },
        after=None,
    )
    await session.commit()
    if spec is None:
        outcome: RevocationOutcome = "not_attempted"
    elif revocation_endpoint is None or oauth_client is None or secret is None:
        outcome = "not_supported"
    else:
        outcome = await _revoke(oauth_client, revocation_endpoint=revocation_endpoint, secret=secret, http=http)
    if outcome == "failed":
        await record_connection_lifecycle_event(
            session,
            record=deleted,
            action="connection.revocation_failed",
            before=None,
            after={"provider_id": deleted.provider_id, "revocation_endpoint": revocation_endpoint},
        )
        await session.commit()
    log = logger.info if outcome != "failed" else logger.warning
    log(
        "Disconnected a connection",
        event="connections.oauth.disconnected",
        data={"provider_id": deleted.provider_id, "connection_id": deleted.id, "revocation": outcome},
    )
    return DisconnectResult(connection=deleted, revocation=outcome)


async def _revoke(
    oauth_client: _OAuthClient,
    *,
    revocation_endpoint: str,
    secret: OAuthTokenSecret,
    http: httpx.AsyncClient | None,
) -> RevocationOutcome:
    # RFC 7009 section 2.1: revoking the refresh token also invalidates access tokens issued from its grant.
    token, hint = (
        (secret.refresh_token, "refresh_token")
        if secret.refresh_token is not None
        else (secret.access_token, "access_token")
    )
    owns_client = http is None
    client = http or oauth_http_client()
    try:
        response = await oauth_client.post(client, revocation_endpoint, {"token": token, "token_type_hint": hint})
    except httpx.HTTPError as exc:
        logger.warning(
            "Connection token revocation request failed",
            event="connections.oauth.revocation_failed",
            data={"reason": redact_text(str(exc))},
        )
        return "failed"
    finally:
        if owns_client:
            await client.aclose()
    if response.status_code == 200:
        return "revoked"
    logger.warning(
        "Connection provider rejected token revocation",
        event="connections.oauth.revocation_rejected",
        data={"http_status": response.status_code, "oauth_error": safe_oauth_error_code(response)},
    )
    return "failed"


def _reset_local_refresh_locks_for_testing() -> None:
    _local_refresh_locks.clear()


__all__ = [
    "CONNECTION_OAUTH_STATE_TTL_SECONDS",
    "ConnectionFlowError",
    "ConnectionFlowForbiddenError",
    "ConnectionFlowHandoff",
    "ConnectionFlowStart",
    "ConnectionOAuthNotConfiguredError",
    "ConnectionReauthRequiredError",
    "ConnectionRefreshError",
    "DisconnectResult",
    "complete_connection_flow",
    "disconnect_user_connection",
    "discard_connection_flow",
    "fresh_connection_secret",
    "peek_connection_flow",
    "start_connection_flow",
    "tenant_from_connection_state",
]
