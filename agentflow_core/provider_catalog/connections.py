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

from agentflow_core.ui_icon_contract import UI_ICON_KEYS
from agentflow_core.utils.validation import is_exact_str

ConnectionAuthMethod = Literal["oauth2_authorization_code"]
ConnectionOperation = Literal["read", "write", "egress"]
ConnectionOwnership = Literal["user", "workspace"]
TokenEndpointAuthMethod = Literal["client_secret_basic", "client_secret_post", "none"]
TokenRequestFormat = Literal["form", "json"]
OAuthAccessModel = Literal["oauth_scopes", "app_permissions"]

CONNECTION_AUTH_METHODS: frozenset[str] = frozenset({"oauth2_authorization_code"})
CONNECTION_OPERATIONS: frozenset[str] = frozenset({"read", "write", "egress"})
CONNECTION_OWNERSHIPS: frozenset[str] = frozenset({"user", "workspace"})
_TOKEN_ENDPOINT_AUTH_METHODS: frozenset[str] = frozenset({"client_secret_basic", "client_secret_post", "none"})
_TOKEN_REQUEST_FORMATS: frozenset[str] = frozenset({"form", "json"})
_ACCESS_MODELS: frozenset[str] = frozenset({"oauth_scopes", "app_permissions"})
_OAUTH_ERROR_CODE_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9-]+$")
_PUBLIC_SETTING_RE = re.compile(r"^[a-z][a-z0-9_]*$")
MAX_RATE_LIMIT_RETRIES = 5
MAX_RATE_LIMIT_WAIT_SECONDS = 60.0

_CAPABILITY_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*$")
_ENV_VAR_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
_FIELD_PATH_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$")


def _require_text(name: str, value: object) -> str:
    if not is_exact_str(value):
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
    """One capability a tool may request, the OAuth scopes it needs, and what it does: ``read``, ``write``
    (changes the member's data at the provider) or ``egress`` (sends data outside the workspace). A tool that
    requires a write or egress capability must declare that operation, which puts its calls under execution
    safety (``framework.tools.execution_safety``).

    A provider whose access is fixed by its app's permissions rather than requested scopes (``app_permissions``)
    declares capabilities without scopes.
    """

    name: str
    scopes: tuple[str, ...]
    operation: ConnectionOperation

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _CAPABILITY_RE.fullmatch(self.name):
            raise ValueError(f"connection capability name {self.name!r} must be dotted lowercase snake_case")
        _require_scopes(f"connection capability {self.name!r} scopes", self.scopes, allow_empty=True)
        if self.operation not in CONNECTION_OPERATIONS:
            raise ValueError(f"connection capability {self.name!r} operation must be one of: read, write, egress")


@dataclass(frozen=True, slots=True)
class OAuthProviderClient:
    """Static OAuth 2.0 client configuration for a provider's authorization server.

    The client id and secret are read from the named environment variables when a flow starts or a token is
    refreshed or revoked; they never live in the manifest. ``authorization_params`` are extra fixed parameters
    the provider needs on the authorization request (for example ``access_type=offline``).

    ``access_model`` says how a grant's reach is set: ``oauth_scopes`` requests the capabilities' scopes on the
    authorization request; ``app_permissions`` sends no scope, because the provider's app registration fixes what
    every grant may read (GitHub Apps, Notion integrations). ``token_request_format`` is how token, refresh and
    revocation requests encode their body. ``reauth_error_codes`` are provider-specific OAuth error codes that,
    like ``invalid_grant``, mean the stored grant is dead.
    """

    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    revocation_endpoint: str | None
    client_id_env: str
    client_secret_env: str | None
    token_endpoint_auth_method: TokenEndpointAuthMethod
    access_model: OAuthAccessModel
    token_request_format: TokenRequestFormat
    reauth_error_codes: tuple[str, ...]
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
        if self.access_model not in _ACCESS_MODELS:
            raise ValueError("oauth access_model must be oauth_scopes or app_permissions")
        if self.token_request_format not in _TOKEN_REQUEST_FORMATS:
            raise ValueError("oauth token_request_format must be form or json")
        if not isinstance(self.reauth_error_codes, tuple) or not all(
            isinstance(code, str) and _OAUTH_ERROR_CODE_RE.fullmatch(code) for code in self.reauth_error_codes
        ):
            raise ValueError("oauth reauth_error_codes must be a tuple of lowercase OAuth error codes")
        if "invalid_grant" in self.reauth_error_codes:
            raise ValueError("oauth reauth_error_codes must not repeat invalid_grant, which always means reconnect")
        _require_scopes("oauth base_scopes", self.base_scopes, allow_empty=True)
        if self.access_model == "app_permissions" and self.base_scopes:
            raise ValueError("an app_permissions OAuth client requests no scopes and must not declare base_scopes")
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
class ConnectionRateLimitPolicy:
    """How the connection client treats a provider's rate-limit responses.

    A response is rate limited when it is HTTP 429, or HTTP 403 carrying ``Retry-After`` or, when
    ``quota_remaining_header`` is set, that header equal to ``0`` (GitHub's exhausted primary quota). The client
    waits for ``Retry-After`` (seconds or an HTTP date), else until ``quota_reset_header`` (epoch seconds), else
    one second doubling per attempt, and retries at most ``max_retries`` times. A wait longer than
    ``max_wait_seconds`` is not slept: the call fails at once with the time to wait.
    """

    max_retries: int
    max_wait_seconds: float
    quota_remaining_header: str | None
    quota_reset_header: str | None

    def __post_init__(self) -> None:
        if type(self.max_retries) is not int or not 0 <= self.max_retries <= MAX_RATE_LIMIT_RETRIES:
            raise ValueError(f"rate limit max_retries must be an integer between 0 and {MAX_RATE_LIMIT_RETRIES}")
        if (
            isinstance(self.max_wait_seconds, bool)
            or not isinstance(self.max_wait_seconds, int | float)
            or not 0 < self.max_wait_seconds <= MAX_RATE_LIMIT_WAIT_SECONDS
        ):
            raise ValueError(
                f"rate limit max_wait_seconds must be greater than 0 and at most {MAX_RATE_LIMIT_WAIT_SECONDS}"
            )
        if (self.quota_remaining_header is None) != (self.quota_reset_header is None):
            raise ValueError("rate limit quota_remaining_header and quota_reset_header are declared together")
        for name in ("quota_remaining_header", "quota_reset_header"):
            value = getattr(self, name)
            if value is not None and (not isinstance(value, str) or not _HEADER_NAME_RE.fullmatch(value)):
                raise ValueError(f"rate limit {name} must be an HTTP header name")


@dataclass(frozen=True, slots=True)
class ConnectionPublicSetting:
    """A non-secret operator setting the app needs to drive a provider's own UI, such as the Google Picker.

    ``name`` is the key the app receives; ``env`` names the environment variable that holds the value. A provider
    is enabled only when every one of its public settings is configured.
    """

    name: str
    env: str

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _PUBLIC_SETTING_RE.fullmatch(self.name):
            raise ValueError("connection public setting name must be lowercase snake_case")
        _require_env_var("connection public setting env", self.env)


@dataclass(frozen=True, slots=True)
class ConnectionProviderSpec:
    """How a provider's accounts are connected and what a connection may reach.

    ``request_headers`` are sent with every API request the connection makes (for example an API version header);
    a tool may override one per request, never ``Authorization``. ``icon`` is the exact UI icon key the app shows
    for the provider.
    """

    icon: str
    auth_methods: tuple[ConnectionAuthMethod, ...]
    ownership: tuple[ConnectionOwnership, ...]
    api_base_urls: tuple[str, ...]
    capabilities: tuple[ConnectionCapability, ...]
    oauth: OAuthProviderClient
    account_identity: ConnectionAccountIdentity
    request_headers: tuple[tuple[str, str], ...]
    rate_limit: ConnectionRateLimitPolicy
    public_settings: tuple[ConnectionPublicSetting, ...]

    def __post_init__(self) -> None:
        self._validate_icon_and_access()
        self._validate_capabilities()
        self._validate_identity_and_headers()
        self._validate_rate_limit_and_settings()

    def _validate_icon_and_access(self) -> None:
        if self.icon not in UI_ICON_KEYS:
            raise ValueError(f"connection icon {self.icon!r} is not a UI icon key")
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

    def _validate_capabilities(self) -> None:
        if not isinstance(self.capabilities, tuple) or not self.capabilities:
            raise ValueError("connection capabilities must be a non-empty tuple")
        if not all(isinstance(capability, ConnectionCapability) for capability in self.capabilities):
            raise ValueError("connection capabilities must contain only ConnectionCapability values")
        names = [capability.name for capability in self.capabilities]
        if len(names) != len(set(names)):
            raise ValueError("connection capabilities contain duplicate names")
        if not isinstance(self.oauth, OAuthProviderClient):
            raise ValueError("connection oauth must be an OAuthProviderClient")
        for capability in self.capabilities:
            if self.oauth.access_model == "oauth_scopes" and not capability.scopes:
                raise ValueError(f"connection capability {capability.name!r} must declare at least one scope")
            if self.oauth.access_model == "app_permissions" and capability.scopes:
                raise ValueError(
                    f"connection capability {capability.name!r} must not declare scopes; the provider's app "
                    "permissions fix what a grant may read"
                )

    def _validate_identity_and_headers(self) -> None:
        if not isinstance(self.account_identity, ConnectionAccountIdentity):
            raise ValueError("connection account_identity must be a ConnectionAccountIdentity")
        if not url_is_under_base(self.account_identity.url, self.api_base_urls):
            raise ValueError("connection account identity url must lie under one of the provider's api_base_urls")
        if not isinstance(self.request_headers, tuple):
            raise ValueError("connection request_headers must be a tuple of (name, value) pairs")
        header_names: list[str] = []
        for pair in self.request_headers:
            if not isinstance(pair, tuple) or len(pair) != 2:
                raise ValueError("connection request_headers entries must be (name, value) pairs")
            header_name, header_value = pair
            if not isinstance(header_name, str) or not _HEADER_NAME_RE.fullmatch(header_name):
                raise ValueError(f"connection request header name {header_name!r} is invalid")
            _require_text(f"connection request header {header_name!r} value", header_value)
            header_names.append(header_name.lower())
        if "authorization" in header_names:
            raise ValueError("connection request_headers must not set Authorization; the connection supplies it")
        if len(header_names) != len(set(header_names)):
            raise ValueError("connection request_headers contain a header twice")

    def _validate_rate_limit_and_settings(self) -> None:
        if not isinstance(self.rate_limit, ConnectionRateLimitPolicy):
            raise ValueError("connection rate_limit must be a ConnectionRateLimitPolicy")
        if not isinstance(self.public_settings, tuple) or not all(
            isinstance(setting, ConnectionPublicSetting) for setting in self.public_settings
        ):
            raise ValueError("connection public_settings must be a tuple of ConnectionPublicSetting values")
        public_names = [setting.name for setting in self.public_settings]
        if len(public_names) != len(set(public_names)):
            raise ValueError("connection public_settings contain a name twice")

    def capability(self, name: str) -> ConnectionCapability:
        for capability in self.capabilities:
            if capability.name == name:
                return capability
        declared = ", ".join(capability.name for capability in self.capabilities)
        raise ValueError(f"Connection capability {name!r} is not declared; declared capabilities: {declared}")

    def capability_names(self) -> tuple[str, ...]:
        return tuple(capability.name for capability in self.capabilities)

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
    "MAX_RATE_LIMIT_RETRIES",
    "MAX_RATE_LIMIT_WAIT_SECONDS",
    "CONNECTION_OPERATIONS",
    "CONNECTION_OWNERSHIPS",
    "ConnectionAccountIdentity",
    "ConnectionAuthMethod",
    "ConnectionCapability",
    "ConnectionOperation",
    "ConnectionOwnership",
    "ConnectionProviderSpec",
    "ConnectionPublicSetting",
    "ConnectionRateLimitPolicy",
    "OAuthAccessModel",
    "OAuthProviderClient",
    "TokenEndpointAuthMethod",
    "TokenRequestFormat",
    "url_is_under_base",
]
