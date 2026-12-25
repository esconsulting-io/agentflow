"""OAuth 2.0 token-endpoint protocol helpers shared by every AgentFlow OAuth client.

MCP server connections (``framework.mcp``) and provider connections (``framework.connections``) both authenticate
to token endpoints, interpret RFC 6749 error bodies and validate app origins.
These helpers hold that protocol behavior once; each caller keeps its own storage and error types.
"""

from __future__ import annotations

import base64
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import SplitResult, quote, urlencode, urlsplit

import httpx
from mcp.client.auth import PKCEParameters
from mcp.shared.auth import OAuthClientInformationFull

from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.public_http import public_http_transport
from agentflow_core.security.redaction import redact_text
from agentflow_core.utils.http_client import create_http_client
from agentflow_core.utils.redis_scripts import get_redis_script

logger = get_logger()

OAUTH_HTTP_TIMEOUT_SECONDS = 15.0

_SAFE_OAUTH_ERROR_CODES = frozenset(
    {
        "invalid_request",
        "invalid_client",
        "invalid_grant",
        "unauthorized_client",
        "unsupported_grant_type",
        "unsupported_token_type",
        "invalid_scope",
        "invalid_target",
        "server_error",
        "temporarily_unavailable",
    }
)
_LOCALHOST_HOSTNAMES = frozenset({"localhost", "127.0.0.1", "::1"})
_HTTPS_SINGLE_LABEL_WILDCARD_PREFIX = "https://*."


class OAuthOriginError(ValueError):
    """An app URL does not satisfy an operator-configured origin allowlist."""


def oauth_http_client(*, timeout_seconds: float = OAUTH_HTTP_TIMEOUT_SECONDS) -> httpx.AsyncClient:
    """An HTTP client for OAuth endpoints: public addresses only, no redirects, no environment proxies."""
    return create_http_client(
        follow_redirects=False,
        timeout=httpx.Timeout(timeout_seconds),
        transport=public_http_transport(),
        trust_env=False,
    )


def apply_token_endpoint_auth(
    *,
    auth_method: str | None,
    client_id: str | None,
    client_secret: str | None,
    data: dict[str, str],
    headers: dict[str, str],
) -> None:
    """Apply token-endpoint client authentication (basic → post → none) to a request in place.

    The authorization-code exchange, the refresh grant and token revocation all authenticate the client
    identically.
    """
    if auth_method == "client_secret_basic" and client_id and client_secret:
        encoded_id = quote(client_id, safe="")
        encoded_secret = quote(client_secret, safe="")
        credentials = base64.b64encode(f"{encoded_id}:{encoded_secret}".encode()).decode()
        headers["Authorization"] = f"Basic {credentials}"
        # RFC 6749 section 2.3: a client MUST NOT use more than one authentication
        # method. Sending client_id in the body alongside the Basic header reads as
        # a second method and is rejected (Linear: "Client must not use multiple
        # authentication methods").
        data.pop("client_id", None)
    elif auth_method == "client_secret_post" and client_secret:
        data["client_secret"] = client_secret
    # auth_method == "none": client_id stays in the body as the sole identifier.


def apply_client_authentication(
    *,
    client_info: OAuthClientInformationFull,
    data: dict[str, str],
    headers: dict[str, str],
) -> None:
    """Apply a stored MCP client registration's token-endpoint authentication in place."""
    apply_token_endpoint_auth(
        auth_method=client_info.token_endpoint_auth_method,
        client_id=str(client_info.client_id) if client_info.client_id else None,
        client_secret=str(client_info.client_secret) if client_info.client_secret else None,
        data=data,
        headers=headers,
    )


@dataclass(frozen=True, slots=True)
class OAuthClient:
    """A resolved client identity, independent of registration and credential storage."""

    client_id: str | None
    client_secret: str | None = field(repr=False)
    auth_method: str | None
    request_format: Literal["form", "json"] = "form"

    @classmethod
    def from_registration(cls, registration: OAuthClientInformationFull) -> OAuthClient:
        return cls(registration.client_id, registration.client_secret, registration.token_endpoint_auth_method)

    async def post(self, http: httpx.AsyncClient, url: str, data: dict[str, str]) -> httpx.Response:
        body = dict(data)
        if self.client_id:
            body["client_id"] = self.client_id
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

    async def exchange_code(
        self,
        http: httpx.AsyncClient,
        url: str,
        *,
        code: str,
        redirect_uri: str,
        code_verifier: str,
        resource: str | None = None,
    ) -> httpx.Response:
        data = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "code_verifier": code_verifier,
        }
        if resource is not None:
            data["resource"] = resource
        return await self.post(http, url, data)

    async def refresh(
        self, http: httpx.AsyncClient, url: str, *, refresh_token: str, resource: str | None = None
    ) -> httpx.Response:
        data = {"grant_type": "refresh_token", "refresh_token": refresh_token}
        if resource is not None:
            data["resource"] = resource
        return await self.post(http, url, data)

    async def revoke(self, http: httpx.AsyncClient, url: str, *, token: str, token_type_hint: str) -> httpx.Response:
        return await self.post(http, url, {"token": token, "token_type_hint": token_type_hint})


def build_authorization_url(
    endpoint: str,
    *,
    client_id: str,
    redirect_uri: str,
    state: str,
    pkce: PKCEParameters,
    scope: str | None = None,
    resource: str | None = None,
    extra_params: Mapping[str, str] | None = None,
) -> str:
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "state": state,
        "code_challenge": pkce.code_challenge,
        "code_challenge_method": "S256",
    }
    if extra_params is not None:
        params = {**extra_params, **params}
    if scope is not None:
        params["scope"] = scope
    if resource is not None:
        params["resource"] = resource
    return f"{endpoint}{'&' if '?' in endpoint else '?'}{urlencode(params)}"


def validate_issuer(
    issuer: str | None,
    *,
    expected: str | None,
    required: bool,
    context: Literal["authorization response", "authorization-server metadata"] = "authorization response",
) -> None:
    if issuer is not None and issuer != expected:
        raise ValueError(f"OAuth {context} issuer does not match the expected issuer")
    if required and issuer is None:
        raise ValueError(f"OAuth {context} is missing the required issuer")


def provider_oauth_error(response: httpx.Response) -> str:
    """Summarize an OAuth error response so failures are diagnosable.

    RFC 6749 section 5.2 error bodies carry the only machine-readable reason a
    provider rejected a request. Without it every failure collapses to a bare
    status code. Only the ``error``/``error_description`` fields are read, and
    the result is redacted by the caller.
    """
    try:
        payload = response.json()
    except ValueError:
        return "no OAuth error body"
    if not isinstance(payload, dict):
        return "no OAuth error body"
    code = payload.get("error")
    if not isinstance(code, str) or not code:
        return "no OAuth error body"
    description = payload.get("error_description")
    if isinstance(description, str) and description:
        return f"{code}: {description}"
    return code


def safe_oauth_error_code(response: httpx.Response) -> str:
    """Expose only known protocol codes, never provider text or credential material."""
    try:
        body = response.json()
    except ValueError:
        return "unrecognized"
    code = body.get("error") if isinstance(body, dict) else None
    # Do not log error_description, error_uri, headers, or an arbitrary error
    # string: providers can echo tokens in any of those fields.
    if isinstance(code, str) and code in _SAFE_OAUTH_ERROR_CODES:
        return code
    return "unrecognized"


def is_definitive_invalid_grant(response: httpx.Response) -> bool:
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


def _parse_allowed_origins(raw: str) -> list[str]:
    return [origin.strip() for origin in raw.split(",") if origin.strip()]


def _split_url(url: str) -> SplitResult:
    try:
        return urlsplit(url)
    except ValueError:  # its message can hold the host or the credentials
        raise OAuthOriginError("redirect_uri must be a valid URL") from None


def url_origin(url: str) -> str:
    """The lowercase ``scheme://host[:port]`` origin of ``url``."""
    parsed = _split_url(url)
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


def validate_url_in_origin_allowlist(url: str, *, allowed_origins_raw: str, setting_name: str) -> str:
    """Validate an app URL against a comma-separated origin allowlist.

    The URL's exact origin must be a member of the allowlist (or match a single-label ``https://*.`` wildcard)
    and use https; http is permitted only for localhost. An empty allowlist is an operator-configuration error.

    Raises:
        OAuthOriginError: The URL or the allowlist is unusable.
    """
    if not isinstance(url, str) or url != url.strip() or not url:
        raise OAuthOriginError("redirect_uri must be a non-empty unpadded string")
    allowed_origins = _parse_allowed_origins(allowed_origins_raw)
    if not allowed_origins:
        raise OAuthOriginError(f"OAuth origins are not configured; set {setting_name}")
    parsed = _split_url(url)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise OAuthOriginError("redirect_uri must use http or https")
    hostname = (parsed.hostname or "").lower()
    if not hostname:
        raise OAuthOriginError("redirect_uri must include a host")
    if parsed.fragment:
        raise OAuthOriginError("redirect_uri must not include a fragment")
    if scheme != "https" and hostname not in _LOCALHOST_HOSTNAMES:
        raise OAuthOriginError("redirect_uri must use https (http is allowed only for localhost)")
    if not _matches_allowed_origin(url_origin(url), allowed_origins):
        raise OAuthOriginError("redirect_uri origin is not in the configured allowlist")
    return url


async def release_redis_lock(redis_client: Any, key: str, owner_token: str) -> None:
    """Compare-and-delete release so a holder only ever drops its own lock."""
    try:
        await get_redis_script(
            redis_client,
            "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end",
        )(keys=[key], args=[owner_token])
    except Exception as exc:  # noqa: BLE001 — release is best-effort; TTL covers a missed delete
        logger.debug(
            "OAuth refresh: Redis lock release failed",
            event="oauth.refresh_lock_release_error",
            data={"reason": redact_text(str(exc))},
            exc_info=True,
        )


__all__ = [
    "OAUTH_HTTP_TIMEOUT_SECONDS",
    "OAuthOriginError",
    "OAuthClient",
    "build_authorization_url",
    "validate_issuer",
    "apply_client_authentication",
    "apply_token_endpoint_auth",
    "is_definitive_invalid_grant",
    "oauth_http_client",
    "provider_oauth_error",
    "release_redis_lock",
    "safe_oauth_error_code",
    "url_origin",
    "validate_url_in_origin_allowlist",
]
