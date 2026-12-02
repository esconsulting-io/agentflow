"""Manifest registry for first-party integrations.

The manifest is the durable catalog for integration-facing provider metadata:
provider ids, auth schemes, credential fields, platform environment fallbacks,
probe bindings, capabilities, and future tool binding slots. A workspace's keys
for API-key manifests are workspace connections
(``framework.connections.workspace_keys``).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Mapping
import contextlib
from dataclasses import dataclass, replace
import re
from typing import Any, Literal

from framework.connections.manifest import ConnectionProviderSpec
from framework.integrations.directory_metadata import validate_directory_metadata

IntegrationAuthScheme = Literal[
    "api_key",
    "bearer_token",
    "oauth_client_credentials",
    "oauth_authorization_code",
    "key_pair",
]
IntegrationCredentialMode = Literal["external_api_key", "managed_key_pair", "managed_oauth_installation", "connection"]
IntegrationAgentBindingType = Literal["sub_agent"]

_AUTH_SCHEMES: frozenset[str] = frozenset(
    {"api_key", "bearer_token", "oauth_client_credentials", "oauth_authorization_code", "key_pair"}
)
_CREDENTIAL_MODES: frozenset[str] = frozenset(
    {"external_api_key", "managed_key_pair", "managed_oauth_installation", "connection"}
)
_AGENT_BINDING_TYPES: frozenset[str] = frozenset({"sub_agent"})
_IDENTIFIER_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_ENV_VAR_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")

_REDDIT_USER_AGENT_DEFAULT = "AccountResearch/1.0"
_SINGLE_FIELD_ID = "api_key"


def _validate_identifier(name: str, value: object) -> None:
    if not isinstance(value, str) or not _IDENTIFIER_RE.fullmatch(value):
        raise ValueError(f"{name} must be a lowercase snake_case identifier")


def _validate_non_empty_text(name: str, value: object) -> None:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"{name} must be a non-empty string without leading or trailing whitespace")


def _validate_optional_text(name: str, value: object) -> None:
    if value is not None:
        _validate_non_empty_text(name, value)


def _validate_env_vars(name: str, value: object) -> None:
    if not isinstance(value, tuple):
        raise ValueError(f"{name} must be a tuple of environment variable names")
    for env_var in value:
        if not isinstance(env_var, str) or not _ENV_VAR_RE.fullmatch(env_var):
            raise ValueError(f"{name} contains invalid environment variable {env_var!r}")


def _validate_str_tuple(name: str, value: object, *, allow_empty: bool = False) -> None:
    if not isinstance(value, tuple):
        raise ValueError(f"{name} must be a tuple of strings")
    if not allow_empty and not value:
        raise ValueError(f"{name} must not be empty")
    for item in value:
        _validate_identifier(name, item)


@dataclass(frozen=True)
class ExternalApiKeyProvider:
    """Compatibility view for the legacy external-key provider catalog."""

    id: str
    display_name: str
    env_vars: tuple[str, ...]
    category: str
    description: str

    def __post_init__(self) -> None:
        _validate_identifier("provider id", self.id)
        _validate_non_empty_text("provider display_name", self.display_name)
        _validate_env_vars("provider env_vars", self.env_vars)
        _validate_identifier("provider category", self.category)
        _validate_non_empty_text("provider description", self.description)


@dataclass(frozen=True)
class IntegrationField:
    """One credential field exposed by an integration manifest.

    ``key_id`` is the provider key id ``/llm/config`` and its resolve-key route
    accept. ``field_id`` names the value within the workspace connection's key.
    ``display_name`` names the value (for example "API key"), ``description``
    says in one sentence where an admin gets it, and ``default`` is the value
    used when an optional field is not configured.
    """

    field_id: str
    key_id: str
    display_name: str
    env_vars: tuple[str, ...]
    description: str
    required: bool = True
    default: str | None = None
    secret: bool = True
    placeholder: str | None = None

    def __post_init__(self) -> None:
        _validate_identifier("field_id", self.field_id)
        _validate_identifier("key_id", self.key_id)
        _validate_non_empty_text("field display_name", self.display_name)
        _validate_env_vars("field env_vars", self.env_vars)
        _validate_non_empty_text("field description", self.description)
        if not isinstance(self.required, bool):
            raise ValueError("field required must be a bool")
        if not isinstance(self.secret, bool):
            raise ValueError("field secret must be a bool")
        _validate_optional_text("field default", self.default)
        _validate_optional_text("field placeholder", self.placeholder)


@dataclass(frozen=True)
class IntegrationProbeBinding:
    """Static binding from a manifest to a registered connection probe."""

    probe_id: str

    def __post_init__(self) -> None:
        _validate_identifier("probe_id", self.probe_id)


@dataclass(frozen=True)
class IntegrationToolBinding:
    """Static catalog binding from an integration to a code-defined tool."""

    tool_name: str
    agent_name: str | None = None
    capability: str | None = None

    def __post_init__(self) -> None:
        _validate_identifier("tool_name", self.tool_name)
        if self.agent_name is not None:
            _validate_non_empty_text("agent_name", self.agent_name)
        if self.capability is not None:
            _validate_identifier("capability", self.capability)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"tool_name": self.tool_name}
        if self.agent_name is not None:
            payload["agent_name"] = self.agent_name
        if self.capability is not None:
            payload["capability"] = self.capability
        return payload


@dataclass(frozen=True)
class IntegrationAgentBinding:
    """Static catalog binding from an integration to a code-defined agent surface."""

    agent_name: str
    binding_type: IntegrationAgentBindingType
    parent_agent_name: str | None = None

    def __post_init__(self) -> None:
        _validate_non_empty_text("agent_name", self.agent_name)
        if self.binding_type not in _AGENT_BINDING_TYPES:
            allowed = ", ".join(sorted(_AGENT_BINDING_TYPES))
            raise ValueError(f"integration agent binding_type must be one of: {allowed}")
        if self.parent_agent_name is not None:
            _validate_non_empty_text("parent_agent_name", self.parent_agent_name)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "agent_name": self.agent_name,
            "binding_type": self.binding_type,
        }
        if self.parent_agent_name is not None:
            payload["parent_agent_name"] = self.parent_agent_name
        return payload


@dataclass(frozen=True)
class IntegrationManifest:
    """Durable provider manifest used by API-key integrations and account connections.

    A ``"connection"`` manifest's credentials live in the ``connections`` store: members connect their own
    accounts, and ``connection`` declares how. Its plain-string ``capabilities`` are its connection capability
    names.
    """

    provider_id: str
    display_name: str
    category: str
    description: str
    auth_scheme: IntegrationAuthScheme
    fields: tuple[IntegrationField, ...]
    docs_url: str | None
    probe: IntegrationProbeBinding | None
    capabilities: tuple[str, ...]
    tool_bindings: tuple[IntegrationToolBinding, ...] = ()
    credential_mode: IntegrationCredentialMode = "external_api_key"
    agent_bindings: tuple[IntegrationAgentBinding, ...] = ()
    connection: ConnectionProviderSpec | None = None
    summary: str | None = None
    topic: str | None = None
    keywords: tuple[str, ...] = ()
    service: str | None = None
    capability_labels: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _validate_identifier("provider_id", self.provider_id)
        _validate_non_empty_text("manifest display_name", self.display_name)
        _validate_identifier("manifest category", self.category)
        _validate_non_empty_text("manifest description", self.description)
        if self.auth_scheme not in _AUTH_SCHEMES:
            raise ValueError(f"Unsupported auth scheme {self.auth_scheme!r}")
        if self.credential_mode not in _CREDENTIAL_MODES:
            allowed = ", ".join(sorted(_CREDENTIAL_MODES))
            raise ValueError(f"Unsupported credential mode {self.credential_mode!r}. Supported modes: {allowed}")
        if not isinstance(self.fields, tuple):
            raise ValueError("manifest fields must be a tuple")
        if self.credential_mode == "external_api_key" and not self.fields:
            raise ValueError("external_api_key manifests must declare at least one field")
        if not all(isinstance(field, IntegrationField) for field in self.fields):
            raise ValueError("manifest fields must contain only IntegrationField values")
        field_ids = [field.field_id for field in self.fields]
        if len(field_ids) != len(set(field_ids)):
            raise ValueError(f"manifest {self.provider_id!r} has duplicate field ids")
        key_ids = [field.key_id for field in self.fields]
        if len(key_ids) != len(set(key_ids)):
            raise ValueError(f"manifest {self.provider_id!r} has duplicate key ids")
        if self.docs_url is not None:
            _validate_non_empty_text("manifest docs_url", self.docs_url)
            if not self.docs_url.startswith("https://"):
                raise ValueError("manifest docs_url must use https")
        if self.probe is not None and not isinstance(self.probe, IntegrationProbeBinding):
            raise ValueError("manifest probe must be an IntegrationProbeBinding")
        if self.credential_mode != "connection":
            # Connection capability names are dotted; _validate_connection checks them against the spec.
            _validate_str_tuple("manifest capabilities", self.capabilities)
        if not isinstance(self.tool_bindings, tuple):
            raise ValueError("manifest tool_bindings must be a tuple")
        if not all(isinstance(binding, IntegrationToolBinding) for binding in self.tool_bindings):
            raise ValueError("manifest tool_bindings must contain only IntegrationToolBinding values")
        if not isinstance(self.agent_bindings, tuple):
            raise ValueError("manifest agent_bindings must be a tuple")
        if not all(isinstance(binding, IntegrationAgentBinding) for binding in self.agent_bindings):
            raise ValueError("manifest agent_bindings must contain only IntegrationAgentBinding values")
        self._validate_connection()

    def _validate_connection(self) -> None:
        if (self.credential_mode == "connection") != (self.connection is not None):
            raise ValueError(
                "a manifest declares a connection section exactly when its credential_mode is 'connection'"
            )
        if self.connection is None:
            return
        validate_directory_metadata(
            summary=self.summary, topic=self.topic, keywords=self.keywords, service=self.service
        )
        if (
            not isinstance(self.capability_labels, tuple)
            or len(self.capability_labels) != len(self.capabilities)
            or any(
                not isinstance(label, str) or not label or label != label.strip() for label in self.capability_labels
            )
        ):
            raise ValueError("connection manifests require one human-readable label per capability")
        if not isinstance(self.connection, ConnectionProviderSpec):
            raise ValueError("manifest connection must be a ConnectionProviderSpec")
        if self.auth_scheme != "oauth_authorization_code":
            raise ValueError("connection manifests use the 'oauth_authorization_code' auth scheme")
        if self.fields:
            raise ValueError("connection manifests store credentials in connections and declare no fields")
        capability_names = tuple(capability.name for capability in self.connection.capabilities)
        if self.capabilities != capability_names:
            raise ValueError("connection manifest capabilities must list its connection capability names in order")

    @property
    def integration_id(self) -> str:
        """The provider id, under the name the integrations API and integration dependencies use."""
        return self.provider_id

    def field(self, field_id: str) -> IntegrationField | None:
        for field in self.fields:
            if field.field_id == field_id:
                return field
        return None

    @property
    def uses_external_api_keys(self) -> bool:
        return self.credential_mode == "external_api_key"

    def tool_bindings_to_dicts(self) -> list[dict[str, Any]]:
        return [binding.to_dict() for binding in self.tool_bindings]

    def agent_bindings_to_dicts(self) -> list[dict[str, Any]]:
        return [binding.to_dict() for binding in self.agent_bindings]


def validate_integration_manifest_agent_bindings(
    registered_agent_names: Collection[str],
    *,
    manifests: Mapping[str, IntegrationManifest] | None = None,
) -> None:
    """Validate manifest-declared agent references against registered code agents."""
    registered = frozenset(registered_agent_names)
    if not registered:
        raise ValueError("Cannot validate integration manifest agent bindings without registered agents")

    manifest_registry = INTEGRATION_MANIFESTS if manifests is None else manifests
    for manifest in manifest_registry.values():
        for binding in manifest.agent_bindings:
            _validate_registered_manifest_agent(
                provider_id=manifest.provider_id,
                field_name="agent_name",
                agent_name=binding.agent_name,
                registered_agent_names=registered,
            )
            if binding.parent_agent_name is not None:
                _validate_registered_manifest_agent(
                    provider_id=manifest.provider_id,
                    field_name="parent_agent_name",
                    agent_name=binding.parent_agent_name,
                    registered_agent_names=registered,
                )
        for binding in manifest.tool_bindings:
            if binding.agent_name is not None:
                _validate_registered_manifest_agent(
                    provider_id=manifest.provider_id,
                    field_name="tool_bindings.agent_name",
                    agent_name=binding.agent_name,
                    registered_agent_names=registered,
                )


def _validate_registered_manifest_agent(
    *,
    provider_id: str,
    field_name: str,
    agent_name: str,
    registered_agent_names: Collection[str],
) -> None:
    if agent_name not in registered_agent_names:
        supported = ", ".join(sorted(registered_agent_names))
        raise ValueError(
            f"Integration manifest {provider_id!r} references unknown {field_name} {agent_name!r}. "
            f"Registered agents: {supported}"
        )


def _field(
    *,
    field_id: str = _SINGLE_FIELD_ID,
    key_id: str,
    display_name: str,
    env_vars: tuple[str, ...],
    description: str,
    required: bool = True,
    default: str | None = None,
    secret: bool = True,
) -> IntegrationField:
    return IntegrationField(
        field_id=field_id,
        key_id=key_id,
        display_name=display_name,
        env_vars=env_vars,
        description=description,
        required=required,
        default=default,
        secret=secret,
    )


def _probe(provider_id: str) -> IntegrationProbeBinding:
    return IntegrationProbeBinding(probe_id=provider_id)


INTEGRATION_MANIFESTS: dict[str, IntegrationManifest] = {
    "newsapi": IntegrationManifest(
        provider_id="newsapi",
        display_name="NewsAPI",
        category="company_news",
        description="Company news article search.",
        auth_scheme="api_key",
        docs_url="https://newsapi.org/docs",
        probe=_probe("newsapi"),
        capabilities=("company_news",),
        fields=(
            _field(
                key_id="newsapi",
                display_name="API key",
                env_vars=("NEWSAPI_API_KEY",),
                description="The API key from your NewsAPI account.",
            ),
        ),
    ),
    "opencorporates": IntegrationManifest(
        provider_id="opencorporates",
        display_name="OpenCorporates",
        category="company_registry",
        description="Company registry API token for higher OpenCorporates limits.",
        auth_scheme="api_key",
        docs_url="https://api.opencorporates.com/documentation/API-Reference",
        probe=_probe("opencorporates"),
        capabilities=("company_registry",),
        fields=(
            _field(
                key_id="opencorporates",
                display_name="API token",
                env_vars=("OPENCORPORATES_API_KEY",),
                description="The API token from your OpenCorporates account.",
            ),
        ),
    ),
    "alpaca": IntegrationManifest(
        provider_id="alpaca",
        display_name="Alpaca Markets",
        category="trading",
        description="Alpaca Markets API credentials for paper or live trading.",
        auth_scheme="api_key",
        docs_url="https://docs.alpaca.markets/docs/authentication",
        probe=_probe("alpaca"),
        capabilities=("trading",),
        fields=(
            _field(
                field_id="api_key_id",
                key_id="alpaca_api_key_id",
                display_name="API key ID",
                env_vars=("ALPACA_API_KEY_ID",),
                description="The API key ID from your Alpaca dashboard.",
            ),
            _field(
                field_id="secret_key",
                key_id="alpaca_secret_key",
                display_name="Secret key",
                env_vars=("ALPACA_SECRET_KEY",),
                description="The secret key shown when you create the Alpaca API key.",
            ),
        ),
    ),
    "perplexity": IntegrationManifest(
        provider_id="perplexity",
        display_name="Perplexity",
        category="web_search",
        description="Web search and research synthesis.",
        auth_scheme="bearer_token",
        docs_url="https://docs.perplexity.ai/docs/getting-started/overview",
        probe=_probe("perplexity"),
        capabilities=("web_search",),
        fields=(
            _field(
                key_id="perplexity",
                display_name="API key",
                env_vars=("PERPLEXITY_API_KEY",),
                description="The API key from your Perplexity API settings.",
            ),
        ),
    ),
    "exa": IntegrationManifest(
        provider_id="exa",
        display_name="Exa",
        category="web_search",
        description="Web search.",
        auth_scheme="api_key",
        docs_url="https://docs.exa.ai/reference/search",
        probe=_probe("exa"),
        capabilities=("web_search",),
        fields=(
            _field(
                key_id="exa",
                display_name="API key",
                env_vars=("EXA_API_KEY",),
                description="The API key from your Exa dashboard.",
            ),
        ),
    ),
    "parallel": IntegrationManifest(
        provider_id="parallel",
        display_name="Parallel",
        category="web_search",
        description="Web search.",
        auth_scheme="api_key",
        docs_url="https://docs.parallel.ai/search/search-quickstart",
        probe=_probe("parallel"),
        capabilities=("web_search",),
        fields=(
            _field(
                key_id="parallel",
                display_name="API key",
                env_vars=("PARALLEL_API_KEY",),
                description="The API key from your Parallel account.",
            ),
        ),
    ),
    "reddit": IntegrationManifest(
        provider_id="reddit",
        display_name="Reddit",
        category="social",
        description="Reddit OAuth credentials (client id, client secret, user agent).",
        auth_scheme="oauth_client_credentials",
        docs_url="https://www.reddit.com/dev/api/oauth/",
        probe=_probe("reddit"),
        capabilities=("social_discussions",),
        fields=(
            _field(
                field_id="client_id",
                key_id="reddit_client_id",
                display_name="Client ID",
                env_vars=("REDDIT_CLIENT_ID",),
                description="The client ID of a script app in your Reddit app preferences.",
            ),
            _field(
                field_id="client_secret",
                key_id="reddit_client_secret",
                display_name="Client secret",
                env_vars=("REDDIT_CLIENT_SECRET",),
                description="The secret of the same Reddit app.",
            ),
            _field(
                field_id="user_agent",
                key_id="reddit_user_agent",
                display_name="User agent",
                env_vars=("REDDIT_USER_AGENT",),
                description="The User-Agent string sent with Reddit API requests.",
                required=False,
                default=_REDDIT_USER_AGENT_DEFAULT,
                secret=False,
            ),
        ),
    ),
    "slack_agent": IntegrationManifest(
        provider_id="slack_agent",
        display_name="Slack",
        category="communications",
        description="Slack workspace OAuth installation and message tools.",
        auth_scheme="oauth_authorization_code",
        credential_mode="managed_oauth_installation",
        docs_url="https://api.slack.com/authentication/oauth-v2",
        probe=None,
        capabilities=(
            "channels_read",
            "users_read",
            "message_history",
            "message_search",
            "message_send",
            "reactions_write",
            "users_read_email",
            "im_write",
        ),
        fields=(),
        tool_bindings=(),
    ),
    "technologychecker": IntegrationManifest(
        provider_id="technologychecker",
        display_name="TechnologyChecker",
        category="technographics",
        description="Company technology-stack enrichment.",
        auth_scheme="bearer_token",
        docs_url="https://technologychecker.io/docs/api-reference/introduction",
        probe=_probe("technologychecker"),
        capabilities=("technology_stack",),
        fields=(
            _field(
                key_id="technologychecker",
                display_name="API key",
                env_vars=("TECHNOLOGYCHECKER_API_KEY",),
                description="The API key from your TechnologyChecker account.",
            ),
        ),
    ),
    "theirstack": IntegrationManifest(
        provider_id="theirstack",
        display_name="TheirStack",
        category="jobs",
        description="Broad public job-posting aggregator.",
        auth_scheme="bearer_token",
        docs_url="https://theirstack.com/en/docs/api-reference",
        probe=_probe("theirstack"),
        capabilities=("job_postings",),
        fields=(
            _field(
                key_id="theirstack",
                display_name="API key",
                env_vars=("THEIRSTACK_API_KEY",),
                description="The API key from your TheirStack account.",
            ),
        ),
    ),
    "x_bearer_token": IntegrationManifest(
        provider_id="x_bearer_token",
        display_name="X Bearer Token",
        category="social",
        description="Recent public X posts and profile signals.",
        auth_scheme="bearer_token",
        docs_url="https://docs.x.com/fundamentals/authentication/oauth-2-0/application-only",
        probe=_probe("x_bearer_token"),
        capabilities=("social_mentions",),
        fields=(
            _field(
                key_id="x_bearer_token",
                display_name="Bearer token",
                env_vars=("X_BEARER_TOKEN", "TWITTER_BEARER_TOKEN"),
                description="The app-only bearer token from your X developer app.",
            ),
        ),
    ),
    "youtube": IntegrationManifest(
        provider_id="youtube",
        display_name="YouTube Data API",
        category="video",
        description="YouTube Data API search and video details.",
        auth_scheme="api_key",
        docs_url="https://developers.google.com/youtube/v3/docs",
        probe=_probe("youtube"),
        capabilities=("video_search", "video_details"),
        fields=(
            _field(
                key_id="youtube",
                display_name="API key",
                env_vars=("GOOGLE_API_KEY",),
                description="A Google Cloud API key with the YouTube Data API v3 enabled.",
            ),
        ),
    ),
}

# Backward-compatible name for existing callers while the service and endpoint
# migrate to manifest terminology.
INTEGRATION_SPECS: Mapping[str, IntegrationManifest] = INTEGRATION_MANIFESTS

EXTERNAL_API_KEY_PROVIDERS: dict[str, ExternalApiKeyProvider] = {
    field.key_id: ExternalApiKeyProvider(
        id=field.key_id,
        display_name=field.display_name,
        env_vars=field.env_vars,
        category=manifest.category,
        description=field.description,
    )
    for manifest in INTEGRATION_MANIFESTS.values()
    if manifest.uses_external_api_keys
    for field in manifest.fields
}

_KEY_ID_TO_LOCATION: dict[str, tuple[str, str]] = {
    field.key_id: (manifest.provider_id, field.field_id)
    for manifest in INTEGRATION_MANIFESTS.values()
    if manifest.uses_external_api_keys
    for field in manifest.fields
}


def register_integration_manifest(manifest: IntegrationManifest) -> None:
    """Register one customer integration without replacing an existing provider."""
    if not isinstance(manifest, IntegrationManifest):
        raise TypeError("manifest must be an IntegrationManifest")
    if manifest.credential_mode == "connection":
        raise ValueError(f"Connection manifest {manifest.provider_id!r} registers with register_connection_provider")
    if manifest.provider_id in INTEGRATION_MANIFESTS or manifest.provider_id in CONNECTION_PROVIDERS:
        raise ValueError(f"Integration manifest {manifest.provider_id!r} is already registered")

    duplicate_key_ids = sorted(field.key_id for field in manifest.fields if field.key_id in _KEY_ID_TO_LOCATION)
    if duplicate_key_ids:
        raise ValueError(
            f"Integration manifest {manifest.provider_id!r} reuses registered key ids: {duplicate_key_ids}"
        )

    INTEGRATION_MANIFESTS[manifest.provider_id] = manifest
    if not manifest.uses_external_api_keys:
        return
    for field in manifest.fields:
        EXTERNAL_API_KEY_PROVIDERS[field.key_id] = ExternalApiKeyProvider(
            id=field.key_id,
            display_name=field.display_name,
            env_vars=field.env_vars,
            category=manifest.category,
            description=field.description,
        )
        _KEY_ID_TO_LOCATION[field.key_id] = (manifest.provider_id, field.field_id)


CONNECTION_PROVIDERS: dict[str, IntegrationManifest] = {}
"""Connection provider manifests by provider id. Their credentials live in the ``connections`` store."""


def register_connection_provider(manifest: IntegrationManifest) -> None:
    """Register a connection provider manifest without replacing an existing provider."""
    if not isinstance(manifest, IntegrationManifest) or manifest.connection is None:
        raise TypeError("connection providers are IntegrationManifest values with a connection section")
    if manifest.provider_id in CONNECTION_PROVIDERS or manifest.provider_id in INTEGRATION_MANIFESTS:
        raise ValueError(f"Integration manifest {manifest.provider_id!r} is already registered")
    CONNECTION_PROVIDERS[manifest.provider_id] = manifest


def get_connection_provider(provider_id: str) -> IntegrationManifest:
    """Return a registered connection provider manifest by exact id."""
    manifest = CONNECTION_PROVIDERS.get(provider_id)
    if manifest is None:
        supported = ", ".join(sorted(CONNECTION_PROVIDERS)) or "none"
        raise ValueError(f"Unknown connection provider {provider_id!r}. Registered connection providers: {supported}")
    return manifest


def connection_provider_display_name(provider_id: str) -> str:
    """The provider's display name, or its id when the deployment no longer enables it.

    Stored connections outlive a provider being turned off; they are still listed (and can be disconnected) under
    their stored provider id.
    """
    manifest = CONNECTION_PROVIDERS.get(provider_id)
    return manifest.display_name if manifest is not None else provider_id


def register_integration_manifest_bindings(
    provider_id: str,
    *,
    tool_bindings: tuple[IntegrationToolBinding, ...] = (),
    agent_bindings: tuple[IntegrationAgentBinding, ...] = (),
) -> None:
    """Add extension-owned catalog bindings to an existing integration manifest."""
    _validate_identifier("provider_id", provider_id)
    if not isinstance(tool_bindings, tuple) or not all(
        isinstance(binding, IntegrationToolBinding) for binding in tool_bindings
    ):
        raise TypeError("tool_bindings must be a tuple of IntegrationToolBinding values")
    if not isinstance(agent_bindings, tuple) or not all(
        isinstance(binding, IntegrationAgentBinding) for binding in agent_bindings
    ):
        raise TypeError("agent_bindings must be a tuple of IntegrationAgentBinding values")
    if not tool_bindings and not agent_bindings:
        raise ValueError("at least one integration tool or agent binding is required")

    manifest = INTEGRATION_MANIFESTS.get(provider_id)
    if manifest is None:
        raise ValueError(f"Cannot add bindings to unregistered integration manifest {provider_id!r}")

    existing_tool_names = {binding.tool_name for binding in manifest.tool_bindings}
    requested_tool_names = [binding.tool_name for binding in tool_bindings]
    duplicate_tool_names = sorted(
        existing_tool_names.intersection(requested_tool_names)
        | {name for name, count in Counter(requested_tool_names).items() if count > 1}
    )
    if duplicate_tool_names:
        raise ValueError(f"Integration manifest {provider_id!r} has duplicate tool bindings: {duplicate_tool_names}")

    existing_agent_edges = {
        (binding.agent_name, binding.binding_type, binding.parent_agent_name) for binding in manifest.agent_bindings
    }
    requested_agent_edges = [
        (binding.agent_name, binding.binding_type, binding.parent_agent_name) for binding in agent_bindings
    ]
    duplicate_agent_edges = sorted(
        existing_agent_edges.intersection(requested_agent_edges)
        | {edge for edge, count in Counter(requested_agent_edges).items() if count > 1}
    )
    if duplicate_agent_edges:
        raise ValueError(f"Integration manifest {provider_id!r} has duplicate agent bindings: {duplicate_agent_edges}")

    INTEGRATION_MANIFESTS[provider_id] = replace(
        manifest,
        tool_bindings=(*manifest.tool_bindings, *tool_bindings),
        agent_bindings=(*manifest.agent_bindings, *agent_bindings),
    )


_PROVIDER_ALIASES = {
    "perplexity_api_key": "perplexity",
    "news_api": "newsapi",
    "news_api_key": "newsapi",
    "newsapi_api_key": "newsapi",
    "x": "x_bearer_token",
    "twitter": "x_bearer_token",
    "twitter_bearer_token": "x_bearer_token",
    "x_api": "x_bearer_token",
    "x_api_key": "x_bearer_token",
    "x_bearer": "x_bearer_token",
    "theirstack_api_key": "theirstack",
    "technology_checker": "technologychecker",
    "technologychecker_api_key": "technologychecker",
    "opencorporates_api_key": "opencorporates",
    "google_api_key": "youtube",
    "youtube_api_key": "youtube",
    "alpaca": "alpaca_api_key_id",
    "alpaca_key_id": "alpaca_api_key_id",
    "alpaca_api_key": "alpaca_api_key_id",
    "alpaca_secret": "alpaca_secret_key",
    "reddit_id": "reddit_client_id",
    "reddit_secret": "reddit_client_secret",
    "reddit_agent": "reddit_user_agent",
}


def integration_providers_for_capability(capability: str) -> tuple[str, ...]:
    """First-party integration ids whose manifest declares ``capability``."""
    return tuple(provider_id for provider_id, spec in INTEGRATION_SPECS.items() if capability in spec.capabilities)


def get_integration_manifest(provider_id: str) -> IntegrationManifest:
    """Return a manifest by exact provider id.

    Manifest ids are exact contracts. This helper deliberately does not trim,
    lowercase, or alias provider ids.
    """
    manifest = INTEGRATION_MANIFESTS.get(provider_id)
    if manifest is None:
        supported = ", ".join(sorted(INTEGRATION_MANIFESTS))
        raise ValueError(f"Unknown integration provider id {provider_id!r}. Supported integrations: {supported}")
    return manifest


def integration_error_details(provider_id: str) -> dict[str, str]:
    """Tool error ``details`` naming the registered integration an admin must set up, by id and display name."""
    return {
        "integration_id": provider_id,
        "integration_display_name": get_integration_manifest(provider_id).display_name,
    }


def is_integration_provider_id(provider_id: str) -> bool:
    return provider_id in INTEGRATION_MANIFESTS


def integration_location_for_key_id(key_id: str) -> tuple[str, str]:
    """Map a canonical underlying key id to ``(provider_id, field_id)``."""
    location = _KEY_ID_TO_LOCATION.get(key_id)
    if location is None:
        raise ValueError(f"No integration field maps to key id {key_id!r}.")
    return location


def key_id_for_field(integration_id: str, field_id: str) -> str:
    """Map an exact ``(integration_id, field_id)`` pair to its runtime key id."""
    manifest = INTEGRATION_MANIFESTS.get(integration_id)
    if manifest is None:
        raise ValueError(f"Unknown integration id {integration_id!r}.")
    field = manifest.field(field_id)
    if field is None:
        raise ValueError(f"Integration {integration_id!r} has no field {field_id!r}.")
    return field.key_id


def integration_key_ids_for_provider(provider_id: str) -> tuple[str, ...]:
    manifest = get_integration_manifest(provider_id)
    return tuple(field.key_id for field in manifest.fields)


def normalize_external_api_key_provider(provider: str) -> str:
    """Normalize legacy external-key provider inputs to canonical runtime key ids.

    This preserves the existing ``/api/v1/llm/config`` compatibility behavior.
    New manifest lookups should use ``get_integration_manifest`` for exact ids.
    """
    normalized = provider.strip().lower().replace("-", "_")
    normalized = _PROVIDER_ALIASES.get(normalized, normalized)
    if normalized not in EXTERNAL_API_KEY_PROVIDERS:
        supported = ", ".join(sorted(EXTERNAL_API_KEY_PROVIDERS))
        raise ValueError(f"Unsupported external API key provider: {provider!r}. Supported providers: {supported}")
    return normalized


def is_external_api_key_provider(provider: str) -> bool:
    with contextlib.suppress(ValueError):
        normalize_external_api_key_provider(provider)
        return True
    return False
