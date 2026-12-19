"""Auth0 as the upstream login for the agent MCP authorization server.

AgentFlow sends the browser to Auth0 with one first-party web client, exchanges the returned code for an Auth0
access token (audience = the configured upstream API), and turns that token into the user identity with the same
verifier and principal builder every AgentFlow request uses. The tenant comes from the verified token claim set by
the configured post-login Action.

The login also asks for ``offline_access``. The Auth0 refresh token it returns is the only upstream credential kept:
encrypted on every grant, it revalidates current permissions before MCP token issuance and lets ``ask_agent`` mint
the user's own short-lived upstream API token for each run (same permissions and audit actor as SPA chat). The Auth0
access token from login identifies the user once and is then dropped; the MCP access token is never forwarded.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final
from urllib.parse import urlencode

from fastapi import HTTPException
import httpx
import jwt

from app.chat_only_access import require_full_member
from app.mcp_server.oauth.config import OAuthServerConfig
from app.middleware.auth.claims import _extract_token_scopes
from app.middleware.auth.principals import build_user_principal
from app.middleware.auth.routing import verify_token_for_request
from framework.identity.principal import AuthenticatedPrincipal
from framework.observability.enhanced_logger import get_logger
from framework.security.redaction import redact_text
from framework.utils.http_client import create_http_client

logger = get_logger()

AUTH0_SCOPE: Final = "openid profile email offline_access"
AUTH0_TIMEOUT_SECONDS: Final = 10.0

# Test seam: an ``httpx`` transport used for the Auth0 code exchange instead of the network.
auth0_transport: httpx.AsyncBaseTransport | None = None


class UpstreamLoginError(Exception):
    """Auth0 login could not be completed. ``description`` is safe to show to the user."""

    def __init__(self, description: str, *, retryable: bool = False) -> None:
        super().__init__(description)
        self.description = description
        self.retryable = retryable


@dataclass(frozen=True, slots=True)
class Auth0Tokens:
    access_token: str
    id_token: str | None
    refresh_token: str | None = None


@dataclass(frozen=True, slots=True)
class UpstreamUser:
    principal: AuthenticatedPrincipal
    subject: str
    tenant: str
    email: str | None
    name: str | None
    permissions: tuple[str, ...]


def auth0_authorize_url(config: OAuthServerConfig, *, state: str) -> str:
    query = urlencode(
        {
            "response_type": "code",
            "client_id": config.auth0_client_id,
            "redirect_uri": config.auth0_callback_url,
            "scope": AUTH0_SCOPE,
            "audience": config.auth0_audience,
            "state": state,
        }
    )
    return f"{config.auth0_issuer}authorize?{query}"


async def exchange_auth0_code(config: OAuthServerConfig, code: str) -> Auth0Tokens:
    """Exchange an Auth0 authorization code for the user's Auth0 access token and OIDC ID token."""
    try:
        async with create_http_client(
            transport=auth0_transport, timeout=AUTH0_TIMEOUT_SECONDS, follow_redirects=False
        ) as client:
            response = await client.post(
                f"{config.auth0_issuer}oauth/token",
                data={
                    "grant_type": "authorization_code",
                    "client_id": config.auth0_client_id,
                    "client_secret": config.auth0_client_secret,
                    "code": code,
                    "redirect_uri": config.auth0_callback_url,
                },
                headers={"Accept": "application/json"},
            )
    except httpx.HTTPError as exc:
        logger.warning(
            f"Auth0 code exchange failed: {type(exc).__name__}", event="agent_mcp.oauth.auth0_exchange_failed"
        )
        raise UpstreamLoginError("Sign-in could not be completed. Please try again.") from exc
    if response.status_code != 200:
        logger.warning(
            f"Auth0 code exchange returned HTTP {response.status_code}",
            event="agent_mcp.oauth.auth0_exchange_failed",
            data={"status": response.status_code, "body": redact_text(response.text, max_chars=512)},
        )
        raise UpstreamLoginError("Sign-in could not be completed. Please try again.")
    try:
        payload = response.json()
    except ValueError as exc:
        raise UpstreamLoginError("Sign-in could not be completed. Please try again.") from exc
    access_token = payload.get("access_token") if isinstance(payload, dict) else None
    if not isinstance(access_token, str) or not access_token:
        raise UpstreamLoginError("Sign-in could not be completed. Please try again.")
    id_token, refresh_token = payload.get("id_token"), payload.get("refresh_token")
    return Auth0Tokens(
        access_token=access_token,
        id_token=id_token if isinstance(id_token, str) and id_token else None,
        refresh_token=refresh_token if isinstance(refresh_token, str) and refresh_token else None,
    )


class UpstreamDelegationError(Exception):
    """The user's Auth0 session can no longer mint an upstream token (revoked, expired, or Auth0 unavailable)."""

    def __init__(self, description: str, *, reconnect: bool) -> None:
        super().__init__(description)
        self.description = description
        self.reconnect = reconnect


async def refresh_auth0_tokens(config: OAuthServerConfig, refresh_token: str) -> Auth0Tokens:
    """Mint a fresh Auth0 access token (audience = the configured upstream API) for the user behind ``refresh_token``.

    With refresh-token rotation on, Auth0 also returns a replacement refresh token that the caller must persist.
    """
    try:
        async with create_http_client(
            transport=auth0_transport, timeout=AUTH0_TIMEOUT_SECONDS, follow_redirects=False
        ) as client:
            response = await client.post(
                f"{config.auth0_issuer}oauth/token",
                data={
                    "grant_type": "refresh_token",
                    "client_id": config.auth0_client_id,
                    "client_secret": config.auth0_client_secret,
                    "refresh_token": refresh_token,
                },
                headers={"Accept": "application/json"},
            )
    except httpx.HTTPError as exc:
        logger.warning(f"Auth0 refresh failed: {type(exc).__name__}", event="agent_mcp.delegation.auth0_refresh_failed")
        raise UpstreamDelegationError("Sign-in is temporarily unavailable. Try again.", reconnect=False) from exc
    if response.status_code != 200:
        error = ""
        try:
            body = response.json()
            error = body.get("error", "") if isinstance(body, dict) else ""
        except ValueError:
            pass
        logger.warning(
            f"Auth0 refresh returned HTTP {response.status_code}",
            event="agent_mcp.delegation.auth0_refresh_failed",
            data={"status": response.status_code, "error": error},
        )
        if response.status_code in (400, 401, 403) and error in (
            "invalid_grant",
            "unauthorized_client",
            "access_denied",
        ):
            raise UpstreamDelegationError(
                "Your sign-in for this connection has expired. Reconnect the agent in your MCP client.",
                reconnect=True,
            )
        raise UpstreamDelegationError("Sign-in is temporarily unavailable. Try again.", reconnect=False)
    try:
        payload = response.json()
    except ValueError as exc:
        raise UpstreamDelegationError("Sign-in returned an invalid response.", reconnect=False) from exc
    access_token = payload.get("access_token") if isinstance(payload, dict) else None
    if not isinstance(access_token, str) or not access_token:
        raise UpstreamDelegationError("Sign-in returned an invalid response.", reconnect=False)
    rotated = payload.get("refresh_token")
    return Auth0Tokens(
        access_token=access_token,
        id_token=None,
        refresh_token=rotated if isinstance(rotated, str) and rotated else None,
    )


async def revoke_auth0_refresh_token(config: OAuthServerConfig, refresh_token: str) -> None:
    """Best effort: end the upstream Auth0 session behind a grant that is being revoked."""
    try:
        async with create_http_client(
            transport=auth0_transport, timeout=AUTH0_TIMEOUT_SECONDS, follow_redirects=False
        ) as client:
            response = await client.post(
                f"{config.auth0_issuer}oauth/revoke",
                json={
                    "client_id": config.auth0_client_id,
                    "client_secret": config.auth0_client_secret,
                    "token": refresh_token,
                },
            )
        if response.status_code != 200:
            logger.warning(
                f"Auth0 refresh-token revocation returned HTTP {response.status_code}",
                event="agent_mcp.delegation.auth0_revoke_failed",
                data={"status": response.status_code},
            )
    except httpx.HTTPError as exc:
        logger.warning(
            f"Auth0 refresh-token revocation failed: {type(exc).__name__}",
            event="agent_mcp.delegation.auth0_revoke_failed",
        )


def _id_token_profile(
    config: OAuthServerConfig, id_token: str | None, *, subject: str
) -> tuple[str | None, str | None]:
    """Email and name from the ID token returned by the same back-channel exchange.

    The token came straight from Auth0's token endpoint over TLS in exchange for our client secret, so OIDC Core
    §3.1.3.7 lets us skip its signature; it must still name our issuer, our client, and the access token's subject.
    The values are display-only (consent page, grant snapshot); identity and tenant come from the access token.
    """
    if id_token is None:
        return None, None
    try:
        claims = jwt.decode(id_token, options={"verify_signature": False, "verify_aud": False, "verify_exp": False})
    except jwt.InvalidTokenError:
        return None, None
    audience = claims.get("aud")
    audiences = audience if isinstance(audience, list) else [audience]
    if (
        claims.get("iss") != config.auth0_issuer
        or config.auth0_client_id not in audiences
        or claims.get("sub") != subject
    ):
        return None, None
    email, name = claims.get("email"), claims.get("name")
    return (
        email.strip() if isinstance(email, str) and email.strip() else None,
        name.strip() if isinstance(name, str) and name.strip() else None,
    )


async def resolve_upstream_user(config: OAuthServerConfig, tokens: Auth0Tokens) -> UpstreamUser:
    """Verify an Auth0 access token and bind its tenant, exactly as an AgentFlow API request would.

    Uses ``verify_token_for_request`` (user trust) and ``build_user_principal`` with no request, so no tenant
    override headers apply. The permission snapshot is the token's permission claims (top-level ``permissions`` and
    the namespaced ``https://useagentflow.co/permissions``), read with the middleware's own extractor.
    """

    try:
        access_token = tokens.access_token
        kind, claims = await verify_token_for_request(None, access_token, purpose="user")
        if kind != "user":
            raise UpstreamLoginError("This sign-in method cannot be used to connect MCP clients.")
        principal = await build_user_principal(claims, raw_token=access_token, request=None)
        require_full_member(principal)
    except HTTPException as exc:
        logger.warning(
            f"Auth0 user token rejected for agent MCP login: HTTP {exc.status_code}",
            event="agent_mcp.oauth.auth0_user_rejected",
            data={"status": exc.status_code},
        )
        if exc.status_code >= 500:
            raise UpstreamLoginError("Sign-in is temporarily unavailable. Please try again.", retryable=True) from exc
        raise UpstreamLoginError("Your account cannot be used to connect this agent.") from exc
    permissions = tuple(_extract_token_scopes({key: value for key, value in claims.items() if key != "scope"}))
    # The raw provider subject, not the canonical ``afp:`` id: the MCP route rebuilds the principal from Auth0-shaped
    # claims, so it must derive exactly the canonical id this user has on every other AgentFlow request.
    subject = principal.identity.subject
    id_email, id_name = _id_token_profile(config, tokens.id_token, subject=subject)
    return UpstreamUser(
        principal=principal,
        subject=subject,
        tenant=principal.tenant_name,
        email=principal.email or id_email,
        name=principal.name or id_name,
        permissions=permissions,
    )
