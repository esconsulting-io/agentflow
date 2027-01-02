"""Credentials AgentFlow issues as the OAuth authorization server for agent MCP servers.

Access tokens are short-lived HS256 JWTs (``typ: at+jwt``, RFC 9068 shape) bound to exactly one resource URL.
Authorization codes and refresh tokens are opaque ``"<tenant>.<43 urlsafe chars>"`` strings: the tenant prefix routes
the token endpoint to the tenant database, and the random part carries a MAC over the tenant so a forged prefix is
rejected before any database is touched. Only the SHA-256 of an opaque token is ever stored.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
import hashlib
import hmac
import re
import secrets
import time
from typing import Any, Final
import uuid

import jwt

from agentflow_core.agent_mcp.contract import INBOX_MCP_PATH, PUBLIC_ID_RE
from agentflow_core.config.settings import settings
from agentflow_core.database.connection import validate_tenant_name

ACCESS_TOKEN_TYPE: Final = "at+jwt"
TOKEN_ALGORITHM: Final = "HS256"
MIN_SECRET_BYTES: Final = 32

_OPAQUE_NONCE_BYTES: Final = 16
_OPAQUE_MAC_BYTES: Final = 16
_OPAQUE_BODY_RE: Final = re.compile(r"^[A-Za-z0-9_-]{43}$")
_PKCE_VERIFIER_RE: Final = re.compile(r"^[A-Za-z0-9._~-]{43,128}$")
_REQUIRED_ACCESS_CLAIMS: Final = ("iss", "aud", "sub", "iat", "exp", "jti")


class McpTokenError(Exception):
    """An access token failed verification. The message is safe to log but is never shown verbatim to clients."""


@dataclass(frozen=True, slots=True)
class McpAccessClaims:
    subject: str
    tenant: str
    public_id: str | None
    grant_id: str
    client_id: str
    scopes: frozenset[str]
    email: str | None
    name: str | None
    permissions: tuple[str, ...]
    # None: issued before AgentFlow recorded where the user signed in.
    login_issuer: str | None
    raw: dict[str, Any]


def agent_mcp_issuer() -> str:
    """The authorization-server issuer: the configured public base URL without a trailing slash."""
    base_url = (settings.AGENT_MCP_PUBLIC_BASE_URL or "").strip().rstrip("/")
    if not base_url.startswith(("https://", "http://")):
        raise RuntimeError("AGENT_MCP_PUBLIC_BASE_URL must be an absolute http(s) origin")
    return base_url


def agent_mcp_token_secret() -> bytes:
    configured = settings.AGENT_MCP_TOKEN_SECRET
    try:
        secret = (configured.get_secret_value() if configured else "").encode()
    except UnicodeEncodeError:
        raise RuntimeError("AGENT_MCP_TOKEN_SECRET must be valid UTF-8 text") from None
    if len(secret) < MIN_SECRET_BYTES:
        raise RuntimeError(f"AGENT_MCP_TOKEN_SECRET must be at least {MIN_SECRET_BYTES} bytes")
    return secret


def derive_agent_mcp_key(purpose: str) -> bytes:
    """Domain-separated key so a MAC computed for one purpose never validates for another."""
    return hmac.new(agent_mcp_token_secret(), f"agentflow-mcp:{purpose}".encode(), hashlib.sha256).digest()


def mint_access_token(
    *,
    resource: str,
    subject: str,
    tenant: str,
    public_id: str | None,
    grant_id: str,
    client_id: str,
    scope: str,
    email: str | None,
    name: str | None,
    permissions: tuple[str, ...],
    login_issuer: str,
) -> tuple[str, int]:
    """Sign an access token for ``resource``. Returns ``(jwt, expires_in_seconds)``.

    ``subject`` is only unique at ``login_issuer``, the identity provider that signed the user in.
    """
    ttl = int(settings.AGENT_MCP_ACCESS_TOKEN_TTL_SECONDS)
    if ttl <= 0:
        raise RuntimeError("AGENT_MCP_ACCESS_TOKEN_TTL_SECONDS must be positive")
    now = int(time.time())
    claims: dict[str, Any] = {
        "iss": agent_mcp_issuer(),
        "aud": resource,
        "sub": subject,
        "iat": now,
        "exp": now + ttl,
        "jti": uuid.uuid4().hex,
        "client_id": client_id,
        "scope": scope,
        "tenant": tenant,
        "mcp_public_id": public_id,
        "mcp_grant_id": grant_id,
        "email": email,
        "name": name,
        "permissions": list(permissions),
        "mcp_login_issuer": login_issuer,
    }
    token = jwt.encode(claims, agent_mcp_token_secret(), algorithm=TOKEN_ALGORITHM, headers={"typ": ACCESS_TOKEN_TYPE})
    return token, ttl


def _required_str(claims: dict[str, Any], name: str) -> str:
    value = claims.get(name)
    if not isinstance(value, str) or not value:
        raise McpTokenError(f"Access token claim {name!r} is missing or not a non-empty string")
    return value


def _optional_str(claims: dict[str, Any], name: str) -> str | None:
    value = claims.get(name)
    if value is not None and not isinstance(value, str):
        raise McpTokenError(f"Access token claim {name!r} must be a string or null")
    return value


def verify_access_token(token: str, *, resource: str) -> McpAccessClaims:
    """Verify signature, ``typ``, issuer, audience (== ``resource``) and expiry, then the claim shapes."""
    try:
        header = jwt.get_unverified_header(token)
    except jwt.InvalidTokenError as exc:
        raise McpTokenError("Access token is not a well-formed JWT") from exc
    if header.get("typ") != ACCESS_TOKEN_TYPE or header.get("alg") != TOKEN_ALGORITHM:
        raise McpTokenError("Access token has the wrong typ or alg header")
    try:
        claims = jwt.decode(
            token,
            agent_mcp_token_secret(),
            algorithms=[TOKEN_ALGORITHM],
            audience=resource,
            issuer=agent_mcp_issuer(),
            options={"require": list(_REQUIRED_ACCESS_CLAIMS), "strict_aud": True},
        )
    except jwt.ExpiredSignatureError as exc:
        raise McpTokenError("Access token has expired") from exc
    except jwt.InvalidTokenError as exc:
        raise McpTokenError(f"Access token failed verification: {type(exc).__name__}") from exc

    tenant = _required_str(claims, "tenant")
    try:
        if validate_tenant_name(tenant) != tenant:
            raise McpTokenError("Access token tenant is not canonical")
    except ValueError as exc:
        raise McpTokenError("Access token tenant is invalid") from exc
    if resource == f"{agent_mcp_issuer()}{INBOX_MCP_PATH}":
        if "mcp_public_id" not in claims or claims["mcp_public_id"] is not None:
            raise McpTokenError("An inbox token cannot name an agent exposure")
        public_id = None
        login_issuer = _required_str(claims, "mcp_login_issuer")
    else:
        login_issuer = _optional_str(claims, "mcp_login_issuer")
        public_id = _required_str(claims, "mcp_public_id")
        if not PUBLIC_ID_RE.match(public_id):
            raise McpTokenError("Access token public id is malformed")
    scope = _required_str(claims, "scope")
    permissions = claims.get("permissions")
    if not isinstance(permissions, list) or not all(isinstance(item, str) for item in permissions):
        raise McpTokenError("Access token claim 'permissions' must be a list of strings")
    return McpAccessClaims(
        subject=_required_str(claims, "sub"),
        tenant=tenant,
        public_id=public_id,
        grant_id=_required_str(claims, "mcp_grant_id"),
        client_id=_required_str(claims, "client_id"),
        scopes=frozenset(scope.split(" ")),
        email=_optional_str(claims, "email"),
        name=_optional_str(claims, "name"),
        permissions=tuple(permissions),
        login_issuer=login_issuer,
        raw=claims,
    )


def _opaque_mac(tenant: str, nonce: bytes) -> bytes:
    return hmac.new(derive_agent_mcp_key("opaque-token"), tenant.encode() + b"." + nonce, hashlib.sha256).digest()[
        :_OPAQUE_MAC_BYTES
    ]


def new_opaque_token(tenant: str) -> str:
    """A fresh authorization code or refresh token routed to ``tenant`` (128-bit nonce + 128-bit tenant MAC)."""
    if validate_tenant_name(tenant) != tenant:
        raise ValueError("tenant must be a canonical tenant name")
    nonce = secrets.token_bytes(_OPAQUE_NONCE_BYTES)
    body = base64.urlsafe_b64encode(nonce + _opaque_mac(tenant, nonce)).rstrip(b"=").decode()
    return f"{tenant}.{body}"


def opaque_token_tenant(token: str) -> str | None:
    """The tenant an opaque token was minted for, or ``None`` when the token is malformed or forged."""
    tenant, separator, body = token.partition(".")
    if not separator or not _OPAQUE_BODY_RE.match(body):
        return None
    try:
        if validate_tenant_name(tenant) != tenant:
            return None
    except ValueError:
        return None
    raw = base64.urlsafe_b64decode(body + "=")
    nonce, mac = raw[:_OPAQUE_NONCE_BYTES], raw[_OPAQUE_NONCE_BYTES:]
    if not hmac.compare_digest(mac, _opaque_mac(tenant, nonce)):
        return None
    return tenant


def hash_opaque_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def is_valid_pkce_verifier(verifier: str) -> bool:
    return bool(_PKCE_VERIFIER_RE.match(verifier))


def pkce_s256_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def pkce_s256_matches(*, verifier: str, challenge: str) -> bool:
    """RFC 7636 S256 check. A malformed verifier never matches."""
    if not is_valid_pkce_verifier(verifier):
        return False
    return hmac.compare_digest(pkce_s256_challenge(verifier), challenge)
