"""Validated settings for the agent MCP OAuth authorization server."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final
from urllib.parse import urlsplit

from pydantic import SecretStr

from agentflow_core.agent_mcp.tokens import agent_mcp_issuer, agent_mcp_token_secret
from agentflow_core.config.agent_mcp_login import DEPRECATED_LOGIN_SETTINGS
from agentflow_core.config.auth_issuers import is_private_host, parse_configured_url, validate_issuer
from agentflow_core.config.settings import local_development_features_enabled, settings, settings as settings_module
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.utils.encryption import get_encryption_service
from agentflow_core.utils.principal_ref import normalize_issuer

logger = get_logger()

OIDC_CALLBACK_PATH: Final = "/oauth/callback/oidc"
AUTH0_CALLBACK_PATH: Final = "/oauth/callback/auth0"
AUTH0_SCOPES: Final = "openid profile email offline_access"


@dataclass(frozen=True, slots=True)
class UpstreamEndpoints:
    """The identity provider's browser login URL and the back-channel URL that receives AgentFlow's client secret."""

    authorization: str
    token: str


@dataclass(frozen=True, slots=True)
class UpstreamLogin:
    """The identity provider that signs users in, and AgentFlow's confidential client there."""

    issuer: str
    client_id: str
    client_secret: SecretStr
    audience: str | None
    scopes: str
    # None: read from the issuer's discovery document and checked on every use.
    endpoints: UpstreamEndpoints | None
    # Configured by the deprecated AGENT_MCP_AUTH0_* settings: Auth0's callback, paths and error codes.
    deprecated_auth0: bool

    @property
    def recorded_issuer(self) -> str:
        """The issuer as grants and principal IDs record it, so a trailing slash does not make another provider."""
        return normalize_issuer(self.issuer)

    @property
    def callback_path(self) -> str:
        return AUTH0_CALLBACK_PATH if self.deprecated_auth0 else OIDC_CALLBACK_PATH


@dataclass(frozen=True, slots=True)
class OAuthServerConfig:
    issuer: str
    upstream: UpstreamLogin
    allowed_redirect_uris: frozenset[str]
    access_token_ttl_seconds: int
    refresh_token_ttl_seconds: int

    @property
    def upstream_callback_url(self) -> str:
        return f"{self.issuer}{self.upstream.callback_path}"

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


def _required_unless_unset(name: str) -> str | None:
    return None if getattr(settings, name) is None else _required(name)


def _configured_endpoint(name: str) -> str | None:
    """An operator-configured endpoint: https, or http to a private host or in local development.

    Like a trusted issuer's ``jwks_url``, an explicitly configured private host is allowed. The client secret and
    refresh tokens go to the token endpoint, so http to a public host is refused in every deployed environment.
    """
    url = _required_unless_unset(name)
    if url is None:
        return None
    parsed = parse_configured_url(url, field="value", setting_name=name)
    if (
        parsed.scheme == "http"
        and not is_private_host(parsed.hostname or "")
        and not local_development_features_enabled()
    ):
        raise RuntimeError(
            f"{name} must use https unless its host is private (a non-public IP address or a single-label host name) "
            "or LOCAL_DEVELOPMENT=true"
        )
    return url


def _oidc_login() -> UpstreamLogin:
    issuer = _required("AGENT_MCP_OIDC_ISSUER")
    validate_issuer(
        issuer, setting_name="AGENT_MCP_OIDC_ISSUER", local_development=local_development_features_enabled()
    )
    scopes = _required("AGENT_MCP_OIDC_SCOPES")
    names = scopes.split(" ")
    if "openid" not in names or any(not name or name != name.strip() for name in names):
        raise RuntimeError("AGENT_MCP_OIDC_SCOPES must be scope names separated by single spaces, including openid")
    authorization = _configured_endpoint("AGENT_MCP_OIDC_AUTHORIZATION_ENDPOINT")
    token = _configured_endpoint("AGENT_MCP_OIDC_TOKEN_ENDPOINT")
    if authorization is not None and token is not None:
        endpoints = UpstreamEndpoints(authorization=authorization, token=token)
    elif authorization is None and token is None:
        endpoints = None
    else:
        raise RuntimeError(
            "Set both AGENT_MCP_OIDC_AUTHORIZATION_ENDPOINT and AGENT_MCP_OIDC_TOKEN_ENDPOINT, or neither to use OIDC "
            "discovery"
        )
    return UpstreamLogin(
        issuer=issuer,
        client_id=_required("AGENT_MCP_OIDC_CLIENT_ID"),
        client_secret=SecretStr(_required("AGENT_MCP_OIDC_CLIENT_SECRET")),
        audience=_required_unless_unset("AGENT_MCP_OIDC_AUDIENCE"),
        scopes=scopes,
        endpoints=endpoints,
        deprecated_auth0=False,
    )


def _deprecated_auth0_login() -> UpstreamLogin:
    issuer = _required("AGENT_MCP_AUTH0_ISSUER")
    if not issuer.startswith("https://") or not issuer.endswith("/"):
        raise RuntimeError("AGENT_MCP_AUTH0_ISSUER must be the Auth0 issuer URL (https://..., with a trailing slash)")
    return UpstreamLogin(
        issuer=issuer,
        client_id=_required("AGENT_MCP_AUTH0_CLIENT_ID"),
        client_secret=SecretStr(_required("AGENT_MCP_AUTH0_CLIENT_SECRET")),
        audience=_required("AGENT_MCP_AUTH0_AUDIENCE"),
        scopes=AUTH0_SCOPES,
        endpoints=UpstreamEndpoints(authorization=f"{issuer}authorize", token=f"{issuer}oauth/token"),
        deprecated_auth0=True,
    )


def _deprecated_login_settings_in_use() -> list[str]:
    return [name for name in DEPRECATED_LOGIN_SETTINGS if getattr(settings, name) is not None]


def report_deprecated_login_settings() -> None:
    """Warn once at startup while any ``AGENT_MCP_AUTH0_*`` setting is set, whether or not the server is enabled."""
    in_use = _deprecated_login_settings_in_use()
    if not in_use:
        return
    listed = "; ".join(f"{name} -> {DEPRECATED_LOGIN_SETTINGS[name]}" for name in in_use)
    logger.warning(
        f"Deprecated agent MCP sign-in settings are in use and will be removed: {listed}. Add the "
        f"{OIDC_CALLBACK_PATH} callback URL at the identity provider before switching. See docs/authentication.md.",
        event="agent_mcp.oauth.config_deprecated",
        data={"settings": [{"name": name, "replacement": DEPRECATED_LOGIN_SETTINGS[name]} for name in in_use]},
    )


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


def _is_redirect_uri(uri: str) -> bool:
    try:
        parts = urlsplit(uri)
    except ValueError:
        return False
    return parts.scheme == "https" and bool(parts.hostname) and not (parts.fragment or parts.username or parts.password)


def load_oauth_server_config() -> OAuthServerConfig:
    """Read and validate every setting the authorization server needs; raises ``RuntimeError`` when incomplete."""
    _reject_scoped_installation()
    issuer = agent_mcp_issuer()
    try:
        # Every grant keeps an encrypted upstream refresh token for current-authority checks; require its key.
        get_encryption_service()
    except ValueError as exc:
        raise RuntimeError(f"Agent MCP needs ENCRYPTION_KEY to store upstream sign-ins: {exc}") from exc
    agent_mcp_token_secret()
    upstream = _deprecated_auth0_login() if _deprecated_login_settings_in_use() else _oidc_login()
    redirect_uris = [uri.strip() for uri in settings.AGENT_MCP_ALLOWED_REDIRECT_URIS.split(",") if uri.strip()]
    for index, uri in enumerate(redirect_uris):
        if not _is_redirect_uri(uri):
            raise RuntimeError(
                f"AGENT_MCP_ALLOWED_REDIRECT_URIS[{index}] must be an https URL without credentials or a fragment"
            )
    access_ttl = int(settings.AGENT_MCP_ACCESS_TOKEN_TTL_SECONDS)
    refresh_ttl = int(settings.AGENT_MCP_REFRESH_TOKEN_TTL_SECONDS)
    if access_ttl <= 0 or refresh_ttl <= 0:
        raise RuntimeError(
            "AGENT_MCP_ACCESS_TOKEN_TTL_SECONDS and AGENT_MCP_REFRESH_TOKEN_TTL_SECONDS must be positive"
        )
    return OAuthServerConfig(
        issuer=issuer,
        upstream=upstream,
        allowed_redirect_uris=frozenset(redirect_uris),
        access_token_ttl_seconds=access_ttl,
        refresh_token_ttl_seconds=refresh_ttl,
    )
