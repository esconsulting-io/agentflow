"""Manifest registry for first-party integrations.

The manifest is the durable catalog for integration-facing provider metadata:
provider ids, auth schemes, credential fields, platform environment fallbacks,
probe bindings, capabilities, and future tool binding slots. Tenant-specific
credential storage remains in ``tenant_integrations`` and runtime key resolution
remains in ``framework.services.tenant_external_api_key_service``.
"""

from __future__ import annotations

from collections.abc import Mapping
import contextlib
from dataclasses import dataclass
import re
from typing import Literal

IntegrationAuthScheme = Literal["api_key", "bearer_token", "oauth_client_credentials"]

_AUTH_SCHEMES: frozenset[str] = frozenset({"api_key", "bearer_token", "oauth_client_credentials"})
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

    ``key_id`` is the runtime resolver key used by existing tools. ``field_id``
    is the credential slot stored under a row in ``tenant_integrations``.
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

    @property
    def platform_env_vars(self) -> tuple[str, ...]:
        """Environment variables checked for platform fallback credentials."""
        return self.env_vars


@dataclass(frozen=True)
class IntegrationProbeBinding:
    """Static binding from a manifest to a registered connection probe."""

    probe_id: str

    def __post_init__(self) -> None:
        _validate_identifier("probe_id", self.probe_id)


@dataclass(frozen=True)
class IntegrationToolBinding:
    """Placeholder for future manifest-to-tool bindings."""

    tool_name: str
    agent_name: str | None = None

    def __post_init__(self) -> None:
        _validate_identifier("tool_name", self.tool_name)
        if self.agent_name is not None:
            _validate_non_empty_text("agent_name", self.agent_name)


@dataclass(frozen=True)
class IntegrationManifest:
    """Durable provider manifest used by API-key integrations and future rails."""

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

    def __post_init__(self) -> None:
        _validate_identifier("provider_id", self.provider_id)
        _validate_non_empty_text("manifest display_name", self.display_name)
        _validate_identifier("manifest category", self.category)
        _validate_non_empty_text("manifest description", self.description)
        if self.auth_scheme not in _AUTH_SCHEMES:
            raise ValueError(f"Unsupported auth scheme {self.auth_scheme!r}")
        if not isinstance(self.fields, tuple) or not self.fields:
            raise ValueError("manifest fields must be a non-empty tuple")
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
        _validate_str_tuple("manifest capabilities", self.capabilities)
        if not isinstance(self.tool_bindings, tuple):
            raise ValueError("manifest tool_bindings must be a tuple")
        if not all(isinstance(binding, IntegrationToolBinding) for binding in self.tool_bindings):
            raise ValueError("manifest tool_bindings must contain only IntegrationToolBinding values")

    @property
    def integration_id(self) -> str:
        """Backward-compatible name used by the existing tenant integration row."""
        return self.provider_id

    def field(self, field_id: str) -> IntegrationField | None:
        for field in self.fields:
            if field.field_id == field_id:
                return field
        return None


IntegrationSpec = IntegrationManifest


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


INTEGRATION_MANIFESTS: Mapping[str, IntegrationManifest] = {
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
                display_name="NewsAPI",
                env_vars=("NEWSAPI_API_KEY",),
                description="Company news article search.",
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
                display_name="OpenCorporates",
                env_vars=("OPENCORPORATES_API_KEY",),
                description="Company registry API token for higher OpenCorporates limits.",
            ),
        ),
    ),
    "openweather": IntegrationManifest(
        provider_id="openweather",
        display_name="OpenWeather",
        category="weather",
        description="Current weather and forecast tools.",
        auth_scheme="api_key",
        docs_url="https://openweathermap.org/api",
        probe=_probe("openweather"),
        capabilities=("weather",),
        fields=(
            _field(
                key_id="openweather",
                display_name="OpenWeather",
                env_vars=("OPENWEATHER_API_KEY",),
                description="Current weather and forecast tools.",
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
                display_name="Perplexity",
                env_vars=("PERPLEXITY_API_KEY",),
                description="Web search and research synthesis.",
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
        capabilities=("social",),
        fields=(
            _field(
                field_id="client_id",
                key_id="reddit_client_id",
                display_name="Reddit Client ID",
                env_vars=("REDDIT_CLIENT_ID",),
                description="Reddit OAuth client id.",
            ),
            _field(
                field_id="client_secret",
                key_id="reddit_client_secret",
                display_name="Reddit Client Secret",
                env_vars=("REDDIT_CLIENT_SECRET",),
                description="Reddit OAuth client secret.",
            ),
            _field(
                field_id="user_agent",
                key_id="reddit_user_agent",
                display_name="Reddit User Agent",
                env_vars=("REDDIT_USER_AGENT",),
                description="Reddit API user agent string.",
                required=False,
                default=_REDDIT_USER_AGENT_DEFAULT,
                secret=False,
            ),
        ),
    ),
    "technologychecker": IntegrationManifest(
        provider_id="technologychecker",
        display_name="TechnologyChecker",
        category="technographics",
        description="Company technology-stack enrichment.",
        auth_scheme="bearer_token",
        docs_url="https://technologychecker.io/docs/api-reference/introduction",
        probe=_probe("technologychecker"),
        capabilities=("technographics",),
        fields=(
            _field(
                key_id="technologychecker",
                display_name="TechnologyChecker",
                env_vars=("TECHNOLOGYCHECKER_API_KEY",),
                description="Company technology-stack enrichment.",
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
        capabilities=("jobs",),
        fields=(
            _field(
                key_id="theirstack",
                display_name="TheirStack",
                env_vars=("THEIRSTACK_API_KEY",),
                description="Broad public job-posting aggregator.",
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
        capabilities=("social",),
        fields=(
            _field(
                key_id="x_bearer_token",
                display_name="X Bearer Token",
                env_vars=("X_BEARER_TOKEN", "TWITTER_BEARER_TOKEN"),
                description="Recent public X posts and profile signals.",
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
        capabilities=("video",),
        fields=(
            _field(
                key_id="youtube",
                display_name="YouTube Data API",
                env_vars=("GOOGLE_API_KEY",),
                description="YouTube Data API search and video details.",
            ),
        ),
    ),
}

# Backward-compatible name for existing callers while the service and endpoint
# migrate to manifest terminology.
INTEGRATION_SPECS: Mapping[str, IntegrationSpec] = INTEGRATION_MANIFESTS

EXTERNAL_API_KEY_PROVIDERS: Mapping[str, ExternalApiKeyProvider] = {
    field.key_id: ExternalApiKeyProvider(
        id=field.key_id,
        display_name=field.display_name,
        env_vars=field.env_vars,
        category=manifest.category,
        description=field.description,
    )
    for manifest in INTEGRATION_MANIFESTS.values()
    for field in manifest.fields
}

_KEY_ID_TO_LOCATION: Mapping[str, tuple[str, str]] = {
    field.key_id: (manifest.provider_id, field.field_id)
    for manifest in INTEGRATION_MANIFESTS.values()
    for field in manifest.fields
}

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
    "openweather_api_key": "openweather",
    "google_api_key": "youtube",
    "youtube_api_key": "youtube",
    "reddit_id": "reddit_client_id",
    "reddit_secret": "reddit_client_secret",
    "reddit_agent": "reddit_user_agent",
}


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


def is_integration_provider_id(provider_id: str) -> bool:
    return provider_id in INTEGRATION_MANIFESTS


def get_integration_manifests() -> list[IntegrationManifest]:
    return [INTEGRATION_MANIFESTS[key] for key in sorted(INTEGRATION_MANIFESTS)]


def get_integration_specs() -> list[IntegrationSpec]:
    return get_integration_manifests()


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


def get_external_api_key_provider_options() -> list[ExternalApiKeyProvider]:
    return [EXTERNAL_API_KEY_PROVIDERS[key] for key in sorted(EXTERNAL_API_KEY_PROVIDERS)]
