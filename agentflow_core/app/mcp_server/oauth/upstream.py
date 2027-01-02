"""The upstream OpenID Connect login behind the agent MCP authorization server.

AgentFlow sends the browser to the configured identity provider with one confidential web client, exchanges the
returned code for an access token, and turns that token into the user identity with the same verifier and principal
builder every AgentFlow request uses. The provider must therefore issue JWT access tokens the user verifier accepts;
the tenant comes from the verified token's tenant claim.

The login asks for the configured scopes, by default including ``offline_access``. The refresh token it returns is the
only upstream credential kept: encrypted on every grant, it revalidates current permissions before MCP token issuance
and lets ``ask_agent`` mint the user's own short-lived upstream API token for each run (same permissions and audit
actor as SPA chat). The access token from login identifies the user once and is then dropped; the MCP access token is
never forwarded.

The client secret, codes and refresh tokens are sent only to the configured or discovered token and revocation
endpoints. A discovered endpoint is checked before each use, redirects are never followed, and a discovery failure is
retryable: no path is guessed from the issuer.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final
from urllib.parse import urlencode, urlsplit, urlunsplit

from fastapi import HTTPException
import httpx
import jwt

from agentflow_core.app.chat_only_access import require_full_member
from agentflow_core.app.mcp_server.oauth.config import OAuthServerConfig, UpstreamEndpoints, UpstreamLogin
from agentflow_core.app.middleware.auth.claims import _extract_token_scopes
from agentflow_core.app.middleware.auth.principals import build_user_principal
from agentflow_core.app.middleware.auth.routing import verify_token_for_request
from agentflow_core.app.middleware.auth.trust import oidc_discovery
from agentflow_core.config.auth_issuers import issuer_key
from agentflow_core.config.settings import local_development_features_enabled
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.oidc_discovery import OidcDiscoveryError, check_discovered_url
from agentflow_core.security.redaction import redact_text
from agentflow_core.utils.http_client import create_http_client
from agentflow_core.utils.validation import is_utf8_encodable, trimmed_str_or_none

logger = get_logger()

UPSTREAM_TIMEOUT_SECONDS: Final = 10.0

# Token-endpoint errors that mean the user must sign in again. ``invalid_grant`` is the only one RFC 6749 §5.2 defines
# for a dead refresh token; OpenID providers add the ``*_required`` ones, and ``access_denied`` refuses this user.
_SIGN_IN_AGAIN_ERRORS: Final = frozenset(
    {"invalid_grant", "access_denied", "interaction_required", "login_required", "consent_required"}
)
# The deprecated Auth0 login keeps counting ``unauthorized_client`` as one too. RFC 6749 defines that error as a problem
# with AgentFlow's own client, and Keycloak returns it for a wrong client secret, which must not cost every user their
# stored sign-in.
_AUTH0_SIGN_IN_AGAIN_ERRORS: Final = frozenset({"invalid_grant", "unauthorized_client", "access_denied"})

# The longest name a principal may have (``BudgetSubject.display_name``).
_MAX_NAME_LENGTH: Final = 255

# A provider may echo even an opaque credential in `error`. Only log recognized protocol errors.
_TOKEN_ERRORS: Final = (
    _SIGN_IN_AGAIN_ERRORS
    | _AUTH0_SIGN_IN_AGAIN_ERRORS
    | {
        "invalid_request",
        "invalid_client",
        "unsupported_grant_type",
        "invalid_scope",
        "server_error",
        "temporarily_unavailable",
    }
)

_SIGN_IN_UNAVAILABLE: Final = "Sign-in is temporarily unavailable. Please try again."

# Test seam: an ``httpx`` transport used for identity-provider requests instead of the network.
upstream_transport: httpx.AsyncBaseTransport | None = None


class UpstreamLoginError(Exception):
    """Upstream login could not be completed. ``description`` is safe to show to the user."""

    def __init__(self, description: str, *, retryable: bool = False) -> None:
        super().__init__(description)
        self.description = description
        self.retryable = retryable


@dataclass(frozen=True, slots=True)
class UpstreamTokens:
    access_token: str
    id_token: str | None
    refresh_token: str | None = None


@dataclass(frozen=True, slots=True)
class UpstreamUser:
    principal: AuthenticatedPrincipal
    subject: str
    # The configured login issuer, as grants record it. None when the verified token came from another trusted issuer,
    # which only the deprecated Auth0 settings accept: such a grant records no issuer rather than a wrong one.
    login_issuer: str | None
    tenant: str
    email: str | None
    name: str | None
    permissions: tuple[str, ...]


async def _checked_discovered_endpoint(url: object, *, field: str) -> str:
    if not isinstance(url, str) or not url:
        raise OidcDiscoveryError(f"Discovery document has no {field}")
    await check_discovered_url(url, field=field, allow_private_network=local_development_features_enabled())
    return url


async def _upstream_endpoints(login: UpstreamLogin) -> UpstreamEndpoints:
    """The provider's configured endpoints, else its discovered ones; raises ``OidcDiscoveryError``.

    Both discovered endpoints are checked every time, so a bad token endpoint stops a login before the user signs in.
    """
    if login.endpoints is not None:
        return login.endpoints
    try:
        metadata = await oidc_discovery.metadata(login.issuer)
        return UpstreamEndpoints(
            authorization=await _checked_discovered_endpoint(
                metadata.authorization_endpoint, field="authorization_endpoint"
            ),
            token=await _checked_discovered_endpoint(metadata.token_endpoint, field="token_endpoint"),
        )
    except OidcDiscoveryError as exc:
        logger.warning(
            f"OIDC discovery failed for agent MCP login issuer {login.issuer}: {redact_text(str(exc), max_chars=500)}",
            event="agent_mcp.oauth.discovery_failed",
            data={"issuer": login.issuer},
        )
        raise


async def upstream_authorize_url(config: OAuthServerConfig, *, state: str) -> str:
    """The provider login URL for one transaction; a discovery failure raises a retryable ``UpstreamLoginError``."""
    login = config.upstream
    try:
        endpoints = await _upstream_endpoints(login)
    except OidcDiscoveryError as exc:
        raise UpstreamLoginError(_SIGN_IN_UNAVAILABLE, retryable=True) from exc
    query = urlencode(
        {
            "response_type": "code",
            "client_id": login.client_id,
            "redirect_uri": config.upstream_callback_url,
            "scope": login.scopes,
            **({"audience": login.audience} if login.audience is not None else {}),
            "state": state,
        }
    )
    # RFC 6749 §3.1: the endpoint's own query component must be kept.
    parts = urlsplit(endpoints.authorization)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, f"{parts.query}&{query}" if parts.query else query, ""))


async def _post_to_provider(
    url: str, *, data: Mapping[str, str] | None = None, json: Mapping[str, str] | None = None
) -> httpx.Response:
    """POST client credentials to a checked provider endpoint. A redirect is returned, never followed."""
    async with create_http_client(
        transport=upstream_transport, timeout=UPSTREAM_TIMEOUT_SECONDS, follow_redirects=False
    ) as client:
        return await client.post(url, data=data, json=json, headers={"Accept": "application/json"})


def _client_credentials(login: UpstreamLogin) -> dict[str, str]:
    return {"client_id": login.client_id, "client_secret": login.client_secret.get_secret_value()}


async def exchange_upstream_code(config: OAuthServerConfig, code: str) -> UpstreamTokens:
    """Exchange an authorization code for the user's upstream access token, ID token and refresh token."""
    login = config.upstream
    try:
        endpoints = await _upstream_endpoints(login)
    except OidcDiscoveryError as exc:
        raise UpstreamLoginError(_SIGN_IN_UNAVAILABLE, retryable=True) from exc
    try:
        response = await _post_to_provider(
            endpoints.token,
            data={
                "grant_type": "authorization_code",
                **_client_credentials(login),
                "code": code,
                "redirect_uri": config.upstream_callback_url,
            },
        )
    except httpx.HTTPError as exc:
        logger.warning(
            f"Upstream code exchange failed: {type(exc).__name__}", event="agent_mcp.oauth.upstream_exchange_failed"
        )
        raise UpstreamLoginError("Sign-in could not be completed. Please try again.") from exc
    if response.status_code != 200:
        logger.warning(
            f"Upstream code exchange returned HTTP {response.status_code}",
            event="agent_mcp.oauth.upstream_exchange_failed",
            data={"status": response.status_code, "error": redact_text(_oauth_error_code(response), max_chars=200)},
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
    return UpstreamTokens(
        access_token=access_token,
        id_token=id_token if isinstance(id_token, str) and id_token else None,
        refresh_token=refresh_token if isinstance(refresh_token, str) and refresh_token else None,
    )


class UpstreamDelegationError(Exception):
    """The user's upstream session cannot mint a token: it ended (``reconnect``) or the provider is unavailable."""

    def __init__(self, description: str, *, reconnect: bool) -> None:
        super().__init__(description)
        self.description = description
        self.reconnect = reconnect


def _oauth_error_code(response: httpx.Response) -> str:
    """The RFC 6749 §5.2 ``error`` code of a token-endpoint failure, or ``""``.

    A provider can put free text there, and that text, like the rest of the body, can hold codes and tokens.
    """
    try:
        body = response.json()
    except ValueError:
        return ""
    error = body.get("error") if isinstance(body, dict) else None
    return error if isinstance(error, str) and error in _TOKEN_ERRORS else ""


async def refresh_upstream_tokens(config: OAuthServerConfig, refresh_token: str) -> UpstreamTokens:
    """Mint a fresh upstream access token for the user behind ``refresh_token``.

    With refresh-token rotation on, the provider also returns a replacement refresh token that the caller must persist.
    """
    login = config.upstream
    try:
        endpoints = await _upstream_endpoints(login)
        response = await _post_to_provider(
            endpoints.token,
            data={"grant_type": "refresh_token", **_client_credentials(login), "refresh_token": refresh_token},
        )
    except (OidcDiscoveryError, httpx.HTTPError) as exc:
        logger.warning(
            f"Upstream refresh failed: {type(exc).__name__}", event="agent_mcp.delegation.upstream_refresh_failed"
        )
        raise UpstreamDelegationError("Sign-in is temporarily unavailable. Try again.", reconnect=False) from exc
    if response.status_code != 200:
        error = _oauth_error_code(response)
        logger.warning(
            f"Upstream refresh returned HTTP {response.status_code}",
            event="agent_mcp.delegation.upstream_refresh_failed",
            data={"status": response.status_code, "error": redact_text(error, max_chars=200)},
        )
        ended = _AUTH0_SIGN_IN_AGAIN_ERRORS if login.deprecated_auth0 else _SIGN_IN_AGAIN_ERRORS
        if response.status_code in (400, 401, 403) and error in ended:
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
    return UpstreamTokens(
        access_token=access_token,
        id_token=None,
        refresh_token=rotated if isinstance(rotated, str) and rotated else None,
    )


async def _post_revocation(login: UpstreamLogin, refresh_token: str) -> httpx.Response | None:
    """Send the revocation request, or return ``None`` when the provider publishes no revocation endpoint."""
    body = {**_client_credentials(login), "token": refresh_token}
    if login.deprecated_auth0:
        return await _post_to_provider(f"{login.issuer}oauth/revoke", json=body)
    if login.endpoints is not None:
        return None
    metadata = await oidc_discovery.metadata(login.issuer)
    if metadata.document.get("revocation_endpoint") is None:
        return None
    url = await _checked_discovered_endpoint(metadata.document["revocation_endpoint"], field="revocation_endpoint")
    return await _post_to_provider(url, data={**body, "token_type_hint": "refresh_token"})


async def revoke_upstream_refresh_token(config: OAuthServerConfig, refresh_token: str) -> None:
    """Best effort: end the upstream session behind a grant that is being revoked (RFC 7009)."""
    try:
        response = await _post_revocation(config.upstream, refresh_token)
    except (OidcDiscoveryError, httpx.HTTPError) as exc:
        logger.warning(
            f"Upstream refresh-token revocation failed: {type(exc).__name__}",
            event="agent_mcp.delegation.upstream_revoke_failed",
        )
        return
    if response is not None and response.status_code != 200:
        logger.warning(
            f"Upstream refresh-token revocation returned HTTP {response.status_code}",
            event="agent_mcp.delegation.upstream_revoke_failed",
            data={"status": response.status_code},
        )


def _displayable(value: object) -> str | None:
    """Profile text the consent page can show and a principal may hold, else ``None``: it is optional."""
    text = trimmed_str_or_none(value)
    return text if text is not None and len(text) <= _MAX_NAME_LENGTH and is_utf8_encodable(text) else None


def _id_token_profile(login: UpstreamLogin, id_token: str | None, *, subject: str) -> tuple[str | None, str | None]:
    """Email and name from the ID token returned by the same back-channel exchange.

    The token came straight from the provider's token endpoint in exchange for our client secret, so OIDC Core
    §3.1.3.7 lets us skip its signature; it must still name our issuer, our client, and the access token's subject.
    The values are display-only (consent page, grant snapshot); identity and tenant come from the access token.
    """
    if id_token is None:
        return None, None
    try:
        claims = jwt.decode(id_token, options={"verify_signature": False, "verify_aud": False, "verify_exp": False})
    except jwt.InvalidTokenError:
        return None, None
    issuer, audience = claims.get("iss"), claims.get("aud")
    audiences = audience if isinstance(audience, list) else [audience]
    if (
        not isinstance(issuer, str)
        or issuer_key(issuer) != issuer_key(login.issuer)
        or login.client_id not in audiences
        or claims.get("sub") != subject
    ):
        return None, None
    return _displayable(claims.get("email")), _displayable(claims.get("name"))


async def resolve_upstream_user(config: OAuthServerConfig, tokens: UpstreamTokens) -> UpstreamUser:
    """Verify an upstream access token and bind its tenant, exactly as an AgentFlow API request would.

    Uses ``verify_token_for_request`` (user trust) and ``build_user_principal`` with no request, so no tenant
    override headers apply. The permission snapshot is the token's permission claims (top-level ``permissions`` and
    the namespaced ``https://useagentflow.co/permissions``), read with the middleware's own extractor.
    """
    login = config.upstream
    try:
        access_token = tokens.access_token
        kind, claims = await verify_token_for_request(None, access_token, purpose="user")
        if kind != "user":
            raise UpstreamLoginError("This sign-in method cannot be used to connect MCP clients.")
        principal = await build_user_principal(claims, raw_token=access_token, request=None)
        require_full_member(principal)
    except HTTPException as exc:
        logger.warning(
            f"Upstream user token rejected for agent MCP login: HTTP {exc.status_code}",
            event="agent_mcp.oauth.upstream_user_rejected",
            data={"status": exc.status_code},
        )
        if exc.status_code >= 500:
            raise UpstreamLoginError(_SIGN_IN_UNAVAILABLE, retryable=True) from exc
        raise UpstreamLoginError("Your account cannot be used to connect this agent.") from exc
    # The MCP route rebuilds the principal as a user of the configured issuer. A token another trusted issuer signed
    # would give its subject the identity of that issuer's user with the same subject.
    from_configured_login = principal.identity.issuer == login.recorded_issuer
    if not login.deprecated_auth0 and not from_configured_login:
        logger.warning(
            f"Upstream access token was issued by {principal.identity.issuer}, not by the configured agent MCP login "
            f"issuer {login.issuer}",
            event="agent_mcp.oauth.upstream_issuer_mismatch",
            data={"issuer": principal.identity.issuer, "configured_issuer": login.issuer},
        )
        raise UpstreamLoginError("This sign-in method cannot be used to connect MCP clients.")
    permissions = tuple(_extract_token_scopes({key: value for key, value in claims.items() if key != "scope"}))
    # The raw provider subject, not the canonical ``afp:`` id: the MCP route rebuilds the principal from user-token
    # claims, so it must derive exactly the canonical id this user has on every other AgentFlow request.
    subject = principal.identity.subject
    id_email, id_name = _id_token_profile(login, tokens.id_token, subject=subject)
    return UpstreamUser(
        principal=principal,
        subject=subject,
        login_issuer=login.recorded_issuer if from_configured_login else None,
        tenant=principal.tenant_name,
        email=principal.email or id_email,
        name=principal.name or id_name,
        permissions=permissions,
    )
