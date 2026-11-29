"""Connection sections of provider manifests.

An ``IntegrationManifest`` whose ``credential_mode`` is ``"connection"`` carries a ``ConnectionProviderSpec``:
how members connect their accounts (static-config OAuth), which capabilities a tool may request and the scopes
each one needs, whether each capability reads or writes, and the API origins the connection client may call.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Literal
from urllib.parse import unquote, urlsplit

ConnectionAuthMethod = Literal["oauth2_authorization_code"]
ConnectionOperation = Literal["read", "write", "egress"]
ConnectionOwnership = Literal["user", "workspace"]
TokenEndpointAuthMethod = Literal["client_secret_basic", "client_secret_post", "none"]

CONNECTION_AUTH_METHODS: frozenset[str] = frozenset({"oauth2_authorization_code"})
CONNECTION_OPERATIONS: frozenset[str] = frozenset({"read", "write", "egress"})
REGISTRABLE_CONNECTION_OPERATIONS: frozenset[str] = frozenset({"read"})
CONNECTION_OWNERSHIPS: frozenset[str] = frozenset({"user", "workspace"})
_TOKEN_ENDPOINT_AUTH_METHODS: frozenset[str] = frozenset({"client_secret_basic", "client_secret_post", "none"})

_CAPABILITY_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*$")
_ENV_VAR_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
_FIELD_PATH_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$")


def _require_text(name: str, value: object) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"{name} must be a non-empty string without surrounding whitespace")
    return value


def _require_https_url(name: str, value: object, *, allow_path: bool = True) -> str:
    url = _require_text(name, value)
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError(f"{name} must be an absolute https URL")
    if parsed.query or parsed.fragment or parsed.username or parsed.password:
        raise ValueError(f"{name} must not include credentials, a query or a fragment")
    if not allow_path and parsed.path not in ("", "/"):
        raise ValueError(f"{name} must be an origin without a path")
    return url


def _require_env_var(name: str, value: object) -> str:
    if not isinstance(value, str) or not _ENV_VAR_RE.fullmatch(value):
        raise ValueError(f"{name} must be an environment variable name")
    return value


def _require_scopes(name: str, value: object, *, allow_empty: bool) -> tuple[str, ...]:
    if not isinstance(value, tuple):
        raise ValueError(f"{name} must be a tuple of scope strings")
    if not allow_empty and not value:
        raise ValueError(f"{name} must declare at least one scope")
    for scope in value:
        if not isinstance(scope, str) or not scope or any(character.isspace() for character in scope):
            raise ValueError(f"{name} contains an invalid scope {scope!r}")
    if len(set(value)) != len(value):
        raise ValueError(f"{name} contains duplicate scopes")
    return value


@dataclass(frozen=True, slots=True)
class ConnectionCapability:
    """One capability a tool may request, the OAuth scopes it needs, and whether it reads or writes."""

    name: str
    scopes: tuple[str, ...]
    operation: ConnectionOperation

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _CAPABILITY_RE.fullmatch(self.name):
            raise ValueError(f"connection capability name {self.name!r} must be dotted lowercase snake_case")
        _require_scopes(f"connection capability {self.name!r} scopes", self.scopes, allow_empty=False)
        if self.operation not in CONNECTION_OPERATIONS:
            raise ValueError(f"connection capability {self.name!r} operation must be one of: read, write, egress")
        if self.operation not in REGISTRABLE_CONNECTION_OPERATIONS:
            raise ValueError(
                f"connection capability {self.name!r} is classified {self.operation!r}; only read capabilities can "
                "be registered until write and egress operations run under injection-resistant execution"
            )


@dataclass(frozen=True, slots=True)
class OAuthProviderClient:
    """Static OAuth 2.0 client configuration for a provider's authorization server.

    The client id and secret are read from the named environment variables when a flow starts or a token is
    refreshed or revoked; they never live in the manifest. ``authorization_params`` are extra fixed parameters
    the provider needs on the authorization request (for example ``access_type=offline``).
    """

    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    revocation_endpoint: str | None
    client_id_env: str
    client_secret_env: str | None
    token_endpoint_auth_method: TokenEndpointAuthMethod
    base_scopes: tuple[str, ...] = ()
    authorization_params: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        _require_https_url("oauth issuer", self.issuer)
        _require_https_url("oauth authorization_endpoint", self.authorization_endpoint)
        _require_https_url("oauth token_endpoint", self.token_endpoint)
        if self.revocation_endpoint is not None:
            _require_https_url("oauth revocation_endpoint", self.revocation_endpoint)
        _require_env_var("oauth client_id_env", self.client_id_env)
        if self.token_endpoint_auth_method not in _TOKEN_ENDPOINT_AUTH_METHODS:
            raise ValueError("oauth token_endpoint_auth_method must be client_secret_basic, client_secret_post or none")
        if self.token_endpoint_auth_method == "none":
            if self.client_secret_env is not None:
                raise ValueError("a public OAuth client (auth method 'none') must not declare client_secret_env")
        else:
            _require_env_var("oauth client_secret_env", self.client_secret_env)
        _require_scopes("oauth base_scopes", self.base_scopes, allow_empty=True)
        if not isinstance(self.authorization_params, tuple):
            raise ValueError("oauth authorization_params must be a tuple of (name, value) pairs")
        reserved = {
            "response_type",
            "client_id",
            "redirect_uri",
            "state",
            "scope",
            "code_challenge",
            "code_challenge_method",
        }
        for pair in self.authorization_params:
            if not isinstance(pair, tuple) or len(pair) != 2:
                raise ValueError("oauth authorization_params entries must be (name, value) pairs")
            param_name, param_value = pair
            _require_text("oauth authorization_params name", param_name)
            _require_text("oauth authorization_params value", param_value)
            if param_name in reserved:
                raise ValueError(f"oauth authorization_params must not set the protocol parameter {param_name!r}")


@dataclass(frozen=True, slots=True)
class ConnectionAccountIdentity:
    """Where the broker reads the connected account's stable id and display label after a grant.

    ``url`` is fetched with the new access token through the connection client, so it must lie under one of the
    provider's ``api_base_urls``. Field paths are dotted keys into the JSON response.
    """

    url: str
    id_field: str
    label_field: str

    def __post_init__(self) -> None:
        _require_https_url("account identity url", self.url)
        for name in ("id_field", "label_field"):
            value = getattr(self, name)
            if not isinstance(value, str) or not _FIELD_PATH_RE.fullmatch(value):
                raise ValueError(f"account identity {name} must be a dotted JSON field path")


@dataclass(frozen=True, slots=True)
class ConnectionProviderSpec:
    """How a provider's accounts are connected and what a connection may reach."""

    auth_methods: tuple[ConnectionAuthMethod, ...]
    ownership: tuple[ConnectionOwnership, ...]
    api_base_urls: tuple[str, ...]
    capabilities: tuple[ConnectionCapability, ...]
    oauth: OAuthProviderClient
    account_identity: ConnectionAccountIdentity

    def __post_init__(self) -> None:
        if not isinstance(self.auth_methods, tuple) or not self.auth_methods:
            raise ValueError("connection auth_methods must be a non-empty tuple")
        for method in self.auth_methods:
            if method not in CONNECTION_AUTH_METHODS:
                raise ValueError(f"Unsupported connection auth method {method!r}")
        if not isinstance(self.ownership, tuple) or not self.ownership:
            raise ValueError("connection ownership must be a non-empty tuple")
        for owner in self.ownership:
            if owner not in CONNECTION_OWNERSHIPS:
                raise ValueError(f"Unsupported connection ownership {owner!r}")
        if not isinstance(self.api_base_urls, tuple) or not self.api_base_urls:
            raise ValueError("connection api_base_urls must be a non-empty tuple")
        for base_url in self.api_base_urls:
            _require_https_url("connection api_base_url", base_url)
            if base_url.endswith("/"):
                raise ValueError(f"connection api_base_url {base_url!r} must not end with '/'")
        if not isinstance(self.capabilities, tuple) or not self.capabilities:
            raise ValueError("connection capabilities must be a non-empty tuple")
        if not all(isinstance(capability, ConnectionCapability) for capability in self.capabilities):
            raise ValueError("connection capabilities must contain only ConnectionCapability values")
        names = [capability.name for capability in self.capabilities]
        if len(names) != len(set(names)):
            raise ValueError("connection capabilities contain duplicate names")
        if not isinstance(self.oauth, OAuthProviderClient):
            raise ValueError("connection oauth must be an OAuthProviderClient")
        if not isinstance(self.account_identity, ConnectionAccountIdentity):
            raise ValueError("connection account_identity must be a ConnectionAccountIdentity")
        if not url_is_under_base(self.account_identity.url, self.api_base_urls):
            raise ValueError("connection account identity url must lie under one of the provider's api_base_urls")

    def capability(self, name: str) -> ConnectionCapability:
        for capability in self.capabilities:
            if capability.name == name:
                return capability
        declared = ", ".join(capability.name for capability in self.capabilities)
        raise ValueError(f"Connection capability {name!r} is not declared; declared capabilities: {declared}")

    def scopes_for(self, capability_names: tuple[str, ...]) -> tuple[str, ...]:
        """The base scopes plus every scope the named capabilities need, in declaration order, deduplicated."""
        scopes: list[str] = list(self.oauth.base_scopes)
        for name in capability_names:
            for scope in self.capability(name).scopes:
                if scope not in scopes:
                    scopes.append(scope)
        return tuple(scopes)


def url_is_under_base(url: str, base_urls: tuple[str, ...]) -> bool:
    """Whether ``url`` has exactly a base URL's origin and lies at or below its path."""
    parsed = urlsplit(url)
    if parsed.username or parsed.password:
        return False
    if any(unquote(segment) in {".", ".."} for segment in parsed.path.split("/")):
        return False
    for base_url in base_urls:
        base = urlsplit(base_url)
        if (parsed.scheme, parsed.netloc.lower()) != (base.scheme, base.netloc.lower()):
            continue
        if not base.path or parsed.path == base.path or parsed.path.startswith(base.path + "/"):
            return True
    return False


__all__ = [
    "CONNECTION_AUTH_METHODS",
    "CONNECTION_OPERATIONS",
    "CONNECTION_OWNERSHIPS",
    "REGISTRABLE_CONNECTION_OPERATIONS",
    "ConnectionAccountIdentity",
    "ConnectionAuthMethod",
    "ConnectionCapability",
    "ConnectionOperation",
    "ConnectionOwnership",
    "ConnectionProviderSpec",
    "OAuthProviderClient",
    "TokenEndpointAuthMethod",
    "url_is_under_base",
]
