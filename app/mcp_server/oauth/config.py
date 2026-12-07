"""Validated settings for the agent MCP OAuth authorization server."""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlsplit

from pydantic import SecretStr

from config import settings as settings_module
from config.settings import settings
from framework.agent_mcp.tokens import agent_mcp_issuer, agent_mcp_token_secret
from framework.utils.encryption import get_encryption_service


@dataclass(frozen=True, slots=True)
class OAuthServerConfig:
    issuer: str
    auth0_issuer: str
    auth0_client_id: str
    auth0_client_secret: str
    auth0_audience: str
    allowed_redirect_uris: frozenset[str]
    access_token_ttl_seconds: int
    refresh_token_ttl_seconds: int

    @property
    def auth0_callback_url(self) -> str:
        return f"{self.issuer}/oauth/callback/auth0"

    @property
    def secure_cookies(self) -> bool:
        """Cookies are ``Secure`` everywhere except a plain-http loopback base URL used for local development."""
        parts = urlsplit(self.issuer)
        return not (parts.scheme == "http" and parts.hostname in {"localhost", "127.0.0.1"})


def _required(name: str) -> str:
    value = getattr(settings, name)
    if isinstance(value, SecretStr):
        value = value.get_secret_value()
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise RuntimeError(f"AGENT_MCP_SERVER_ENABLED requires {name} (a non-empty value without surrounding spaces)")
    return value


_SCOPE_PROVIDER_SETTINGS = (
    "AGENTFLOW_RUNTIME_AUTH_PROVIDER",
    "AGENTFLOW_SCOPE_DIRECTORY_PROVIDER",
    "AGENTFLOW_SCOPE_RESOLVER_PROVIDER",
)


def _reject_scoped_installation() -> None:
    """Agent MCP principals are tenant-level: they carry no verified runtime scope path or scoped budget context.

    On an installation that partitions runtime by scope, such a principal would see tenant-wide resources, so
    agent MCP refuses to start there until scope arrives through the provider interface.
    """
    scoped = [name for name in _SCOPE_PROVIDER_SETTINGS if getattr(settings_module, name) != "default"]
    if settings_module.RUNTIME_SCOPE_PARTITIONING_ENABLED:
        scoped.append("RUNTIME_SCOPE_PARTITIONING_ENABLED")
    if scoped:
        raise RuntimeError(
            "AGENT_MCP_SERVER_ENABLED is not supported on scoped installations yet (set: "
            + ", ".join(scoped)
            + "); agent MCP requests carry no verified runtime scope"
        )


def load_oauth_server_config() -> OAuthServerConfig:
    """Read and validate every setting the authorization server needs; raises ``RuntimeError`` when incomplete."""
    _reject_scoped_installation()
    issuer = agent_mcp_issuer()
    try:
        # Every grant keeps an encrypted Auth0 refresh token for current-authority checks; require its key.
        get_encryption_service()
    except ValueError as exc:
        raise RuntimeError(f"Agent MCP needs ENCRYPTION_KEY to store upstream sign-ins: {exc}") from exc
    agent_mcp_token_secret()
    auth0_issuer = _required("AGENT_MCP_AUTH0_ISSUER")
    if not auth0_issuer.startswith("https://") or not auth0_issuer.endswith("/"):
        raise RuntimeError("AGENT_MCP_AUTH0_ISSUER must be the Auth0 issuer URL (https://..., with a trailing slash)")
    redirect_uris = [uri.strip() for uri in settings.AGENT_MCP_ALLOWED_REDIRECT_URIS.split(",") if uri.strip()]
    for uri in redirect_uris:
        parts = urlsplit(uri)
        if parts.scheme != "https" or not parts.hostname or parts.fragment or parts.username or parts.password:
            raise RuntimeError(f"AGENT_MCP_ALLOWED_REDIRECT_URIS entries must be https URLs without fragments: {uri}")
    access_ttl = int(settings.AGENT_MCP_ACCESS_TOKEN_TTL_SECONDS)
    refresh_ttl = int(settings.AGENT_MCP_REFRESH_TOKEN_TTL_SECONDS)
    if access_ttl <= 0 or refresh_ttl <= 0:
        raise RuntimeError(
            "AGENT_MCP_ACCESS_TOKEN_TTL_SECONDS and AGENT_MCP_REFRESH_TOKEN_TTL_SECONDS must be positive"
        )
    return OAuthServerConfig(
        issuer=issuer,
        auth0_issuer=auth0_issuer,
        auth0_client_id=_required("AGENT_MCP_AUTH0_CLIENT_ID"),
        auth0_client_secret=_required("AGENT_MCP_AUTH0_CLIENT_SECRET"),
        auth0_audience=_required("AGENT_MCP_AUTH0_AUDIENCE"),
        allowed_redirect_uris=frozenset(redirect_uris),
        access_token_ttl_seconds=access_ttl,
        refresh_token_ttl_seconds=refresh_ttl,
    )
