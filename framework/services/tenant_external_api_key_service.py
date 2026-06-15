"""Tenant-scoped external API key overrides (first-party integrations).

External tool keys ("integrations") use the same encrypted, tenant-database
storage as BYO LLM keys, but their runtime policy is simpler: use a tenant key
when present, otherwise fall back to the platform environment key. Once a tenant
credential exists, decryption failures fail closed instead of silently crossing
over to platform credentials.

Storage lives in the dedicated ``tenant_integrations`` table (one row per
integration). Multi-field integrations (Reddit's three credentials) group their
fields under one row. The runtime resolver and every tool call site still work
in terms of the underlying *key id* (``perplexity``, ``reddit_client_id``,
``youtube``, …); the service maps each key id to its ``(integration_id,
field_id)`` location internally.
"""

from collections import OrderedDict
import contextlib
from dataclasses import dataclass
from datetime import datetime
from functools import cache
import hashlib
import os
import time

import sqlalchemy as sa
from sqlalchemy.exc import ProgrammingError

from framework.context.tool_context import get_tenant_id
from framework.database._sqlstate import PG_UNDEFINED_TABLE, sqlstate
from framework.database.connection import get_current_tenant, get_database, tenant_context
from framework.database.migration_models import TenantIntegrationModel
from framework.logging.enhanced_logger import get_logger
from framework.utils.encryption import get_encryption_service

logger = get_logger()

_KEY_CACHE_TTL = 30
_KEY_CACHE_MAX = 1000

# Status values persisted on ``tenant_integrations.status``.
INTEGRATION_STATUS_UNCONFIGURED = "unconfigured"
INTEGRATION_STATUS_CONFIGURED = "configured"
INTEGRATION_STATUS_CONNECTED = "connected"
INTEGRATION_STATUS_ERROR = "error"


@dataclass(frozen=True)
class ExternalApiKeyProvider:
    id: str
    display_name: str
    env_vars: tuple[str, ...]
    category: str
    description: str


EXTERNAL_API_KEY_PROVIDERS: dict[str, ExternalApiKeyProvider] = {
    "perplexity": ExternalApiKeyProvider(
        id="perplexity",
        display_name="Perplexity",
        env_vars=("PERPLEXITY_API_KEY",),
        category="web_search",
        description="Web search and research synthesis.",
    ),
    "newsapi": ExternalApiKeyProvider(
        id="newsapi",
        display_name="NewsAPI",
        env_vars=("NEWSAPI_API_KEY",),
        category="company_news",
        description="Company news article search.",
    ),
    "x_bearer_token": ExternalApiKeyProvider(
        id="x_bearer_token",
        display_name="X Bearer Token",
        env_vars=("X_BEARER_TOKEN", "TWITTER_BEARER_TOKEN"),
        category="social",
        description="Recent public X posts and profile signals.",
    ),
    "reddit_client_id": ExternalApiKeyProvider(
        id="reddit_client_id",
        display_name="Reddit Client ID",
        env_vars=("REDDIT_CLIENT_ID",),
        category="social",
        description="Reddit OAuth client id.",
    ),
    "reddit_client_secret": ExternalApiKeyProvider(
        id="reddit_client_secret",
        display_name="Reddit Client Secret",
        env_vars=("REDDIT_CLIENT_SECRET",),
        category="social",
        description="Reddit OAuth client secret.",
    ),
    "reddit_user_agent": ExternalApiKeyProvider(
        id="reddit_user_agent",
        display_name="Reddit User Agent",
        env_vars=("REDDIT_USER_AGENT",),
        category="social",
        description="Reddit API user agent string.",
    ),
    "theirstack": ExternalApiKeyProvider(
        id="theirstack",
        display_name="TheirStack",
        env_vars=("THEIRSTACK_API_KEY",),
        category="jobs",
        description="Broad public job-posting aggregator.",
    ),
    "technologychecker": ExternalApiKeyProvider(
        id="technologychecker",
        display_name="TechnologyChecker",
        env_vars=("TECHNOLOGYCHECKER_API_KEY",),
        category="technographics",
        description="Company technology-stack enrichment.",
    ),
    "opencorporates": ExternalApiKeyProvider(
        id="opencorporates",
        display_name="OpenCorporates",
        env_vars=("OPENCORPORATES_API_KEY",),
        category="company_registry",
        description="Company registry API token for higher OpenCorporates limits.",
    ),
    "openweather": ExternalApiKeyProvider(
        id="openweather",
        display_name="OpenWeather",
        env_vars=("OPENWEATHER_API_KEY",),
        category="weather",
        description="Current weather and forecast tools.",
    ),
    "youtube": ExternalApiKeyProvider(
        id="youtube",
        display_name="YouTube Data API",
        env_vars=("GOOGLE_API_KEY",),
        category="video",
        description="YouTube Data API search and video details.",
    ),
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


def normalize_external_api_key_provider(provider: str) -> str:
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


# ---------------------------------------------------------------------------
# Integration spec model: groups the underlying key ids into integrations.
# ---------------------------------------------------------------------------

# The single integration whose fields span multiple underlying key ids.
_REDDIT_INTEGRATION_ID = "reddit"
_REDDIT_FIELD_TO_KEY_ID = {
    "client_id": "reddit_client_id",
    "client_secret": "reddit_client_secret",
    "user_agent": "reddit_user_agent",
}
# Reddit's user agent is optional at runtime: the consuming tool falls back to
# this built-in default when neither a tenant nor platform value is present
# (see tools/research/account_research/sources/reddit.py). The save/test flow
# must honor that, not treat a missing user_agent as broken.
_REDDIT_USER_AGENT_DEFAULT = "AccountResearch/1.0"
# field_id -> (required, default) for fields whose requiredness diverges from
# the all-required-by-default contract. Only reddit's user_agent diverges today.
_REDDIT_FIELD_OVERRIDES: dict[str, tuple[bool, str | None]] = {
    "user_agent": (False, _REDDIT_USER_AGENT_DEFAULT),
}
# Single-field integrations store their lone credential under this field id.
_SINGLE_FIELD_ID = "api_key"


@dataclass(frozen=True)
class IntegrationField:
    """One credential field within an integration.

    ``key_id`` is the canonical underlying provider key id that the runtime
    resolver and tool call sites use. ``field_id`` is the field's identifier
    within the integration row's ``encrypted_credentials`` / ``credentials_metadata``
    JSON objects.

    ``required`` mirrors the consuming tool's contract: a field is required when
    the tool cannot run without it. ``default`` is the value the tool falls back
    to at runtime for a non-required field (so save/test must not treat a missing
    non-required field as broken).
    """

    field_id: str
    key_id: str
    display_name: str
    env_vars: tuple[str, ...]
    description: str
    required: bool = True
    default: str | None = None


@dataclass(frozen=True)
class IntegrationSpec:
    """A first-class integration grouping one or more credential fields."""

    integration_id: str
    display_name: str
    category: str
    description: str
    fields: tuple[IntegrationField, ...]

    def field(self, field_id: str) -> IntegrationField | None:
        for field in self.fields:
            if field.field_id == field_id:
                return field
        return None


def _build_integration_specs() -> dict[str, IntegrationSpec]:
    """Build INTEGRATION_SPECS from EXTERNAL_API_KEY_PROVIDERS (reddit grouped)."""
    specs: dict[str, IntegrationSpec] = {}

    # Reddit groups its three underlying key ids under one integration.
    reddit_fields = tuple(
        IntegrationField(
            field_id=field_id,
            key_id=key_id,
            display_name=EXTERNAL_API_KEY_PROVIDERS[key_id].display_name,
            env_vars=EXTERNAL_API_KEY_PROVIDERS[key_id].env_vars,
            description=EXTERNAL_API_KEY_PROVIDERS[key_id].description,
            required=_REDDIT_FIELD_OVERRIDES.get(field_id, (True, None))[0],
            default=_REDDIT_FIELD_OVERRIDES.get(field_id, (True, None))[1],
        )
        for field_id, key_id in _REDDIT_FIELD_TO_KEY_ID.items()
    )
    specs[_REDDIT_INTEGRATION_ID] = IntegrationSpec(
        integration_id=_REDDIT_INTEGRATION_ID,
        display_name="Reddit",
        category="social",
        description="Reddit OAuth credentials (client id, client secret, user agent).",
        fields=reddit_fields,
    )

    reddit_key_ids = set(_REDDIT_FIELD_TO_KEY_ID.values())
    for key_id, provider in EXTERNAL_API_KEY_PROVIDERS.items():
        if key_id in reddit_key_ids:
            continue
        specs[key_id] = IntegrationSpec(
            integration_id=key_id,
            display_name=provider.display_name,
            category=provider.category,
            description=provider.description,
            fields=(
                IntegrationField(
                    field_id=_SINGLE_FIELD_ID,
                    key_id=key_id,
                    display_name=provider.display_name,
                    env_vars=provider.env_vars,
                    description=provider.description,
                ),
            ),
        )
    return specs


INTEGRATION_SPECS: dict[str, IntegrationSpec] = _build_integration_specs()

# key id -> (integration_id, field_id)
_KEY_ID_TO_LOCATION: dict[str, tuple[str, str]] = {
    field.key_id: (spec.integration_id, field.field_id) for spec in INTEGRATION_SPECS.values() for field in spec.fields
}
# integration_id -> tuple of underlying key ids it owns
_INTEGRATION_KEY_IDS: dict[str, tuple[str, ...]] = {
    spec.integration_id: tuple(field.key_id for field in spec.fields) for spec in INTEGRATION_SPECS.values()
}


def get_integration_specs() -> list[IntegrationSpec]:
    return [INTEGRATION_SPECS[key] for key in sorted(INTEGRATION_SPECS)]


def integration_location_for_key_id(key_id: str) -> tuple[str, str]:
    """Map a canonical underlying key id to ``(integration_id, field_id)``."""
    location = _KEY_ID_TO_LOCATION.get(key_id)
    if location is None:
        raise ValueError(f"No integration field maps to key id {key_id!r}.")
    return location


def key_id_for_field(integration_id: str, field_id: str) -> str:
    """Map an ``(integration_id, field_id)`` to its canonical underlying key id."""
    spec = INTEGRATION_SPECS.get(integration_id)
    if spec is None:
        raise ValueError(f"Unknown integration id {integration_id!r}.")
    field = spec.field(field_id)
    if field is None:
        raise ValueError(f"Integration {integration_id!r} has no field {field_id!r}.")
    return field.key_id


@dataclass(frozen=True)
class IntegrationFieldStatus:
    field_id: str
    key_id: str
    display_name: str
    description: str
    tenant_configured: bool
    platform_configured: bool
    last_four: str | None


@dataclass(frozen=True)
class IntegrationStatus:
    integration_id: str
    display_name: str
    category: str
    description: str
    status: str
    is_active: bool
    last_tested_at: datetime | None
    last_test_error: str | None
    fields: tuple[IntegrationFieldStatus, ...]


def _platform_api_key(key_id: str) -> str | None:
    spec = EXTERNAL_API_KEY_PROVIDERS[key_id]
    for env_var in spec.env_vars:
        value = os.getenv(env_var)
        if value and value.strip():
            return value.strip()
    return None


def _platform_configured(key_id: str) -> bool:
    return _platform_api_key(key_id) is not None


def _current_tenant() -> str | None:
    return get_tenant_id() or get_current_tenant()


class TenantExternalApiKeyService:
    """Resolve and store tenant overrides for non-LLM provider API keys."""

    def __init__(self) -> None:
        self._encryption = None
        # Cache is keyed by (tenant_id, key_id) — the underlying provider key id.
        self._key_cache: OrderedDict[tuple[str, str], tuple[str | None, float]] = OrderedDict()

    def _get_encryption(self):
        if self._encryption is None:
            try:
                self._encryption = get_encryption_service()
            except ValueError as exc:
                logger.warning(f"Encryption service not available: {exc}. Tenant external API keys will not work.")
                raise ValueError(
                    "ENCRYPTION_KEY environment variable must be set to use tenant-provided API keys. "
                    "Set ENCRYPTION_KEY to a 64-character hex string (32 bytes)."
                ) from exc
        return self._encryption

    @contextlib.asynccontextmanager
    async def _database_for_tenant(self, tenant_id: str):
        async with tenant_context(tenant_id):
            yield await get_database()

    @staticmethod
    def _key_metadata(api_key: str) -> tuple[str, str]:
        stripped = api_key.strip()
        return stripped[-4:] if len(stripped) >= 4 else stripped, hashlib.sha256(stripped.encode()).hexdigest()

    def invalidate_tenant_cache(self, tenant_id: str, key_id: str | None = None) -> None:
        """Invalidate cached resolutions for a tenant.

        When ``key_id`` is ``None`` every cached key for the tenant is dropped.
        """
        stale_keys = [
            cache_key
            for cache_key in self._key_cache
            if cache_key[0] == tenant_id and (key_id is None or cache_key[1] == key_id)
        ]
        for cache_key in stale_keys:
            del self._key_cache[cache_key]

    def _invalidate_integration_cache(self, tenant_id: str, integration_id: str) -> None:
        for key_id in _INTEGRATION_KEY_IDS.get(integration_id, ()):
            self.invalidate_tenant_cache(tenant_id, key_id)

    async def resolve_api_key(self, tenant_id: str | None, provider: str) -> str | None:
        """Return tenant override key, else the platform environment key.

        ``provider`` is the underlying key id (or an alias). Resolution falls
        back to the platform env key when no tenant credential exists for the
        field; a present-but-undecryptable credential fails closed.
        """
        key_id = normalize_external_api_key_provider(provider)
        if tenant_id:
            tenant_key = await self._get_tenant_key(tenant_id, key_id)
            if tenant_key:
                logger.debug(f"Using tenant external API key for {tenant_id}/{key_id}")
                return tenant_key
        return _platform_api_key(key_id)

    async def save_integration_credentials(
        self,
        *,
        tenant_id: str,
        integration_id: str,
        credentials: dict[str, str],
        user_id: str,
    ) -> TenantIntegrationModel:
        """Replace the active integration row's credentials.

        ``credentials`` maps each provided field id to its plaintext value. The
        integration id and every field id are validated against the spec, values
        must be non-empty, and the whole credential set replaces the active row's
        ``encrypted_credentials`` / ``credentials_metadata`` (the row is upserted
        when absent). Cache entries for every underlying key id of the
        integration are invalidated.
        """
        spec = INTEGRATION_SPECS.get(integration_id)
        if spec is None:
            supported = ", ".join(sorted(INTEGRATION_SPECS))
            raise ValueError(f"Unknown integration id {integration_id!r}. Supported integrations: {supported}")
        if not credentials:
            raise ValueError(f"No credentials provided for integration {integration_id!r}.")

        valid_field_ids = {field.field_id for field in spec.fields}
        encryption = self._get_encryption()
        encrypted_credentials: dict[str, str] = {}
        credentials_metadata: dict[str, dict[str, str]] = {}
        for field_id, raw_value in credentials.items():
            if field_id not in valid_field_ids:
                allowed = ", ".join(sorted(valid_field_ids))
                raise ValueError(f"Integration {integration_id!r} has no field {field_id!r}. Allowed fields: {allowed}")
            if raw_value is None or not isinstance(raw_value, str) or not raw_value.strip():
                raise ValueError(f"Credential value for {integration_id!r}.{field_id!r} cannot be empty.")
            value = raw_value.strip()
            encrypted_credentials[field_id] = encryption.encrypt(value)
            last_four, fingerprint = self._key_metadata(value)
            credentials_metadata[field_id] = {"last_four": last_four, "fingerprint": fingerprint}

        async with self._database_for_tenant(tenant_id) as db, db.async_session_factory() as session:
            result = await session.execute(
                sa.select(TenantIntegrationModel).where(
                    sa.and_(
                        TenantIntegrationModel.integration_id == integration_id,
                        TenantIntegrationModel.deleted_at.is_(None),
                    )
                )
            )
            existing = result.scalar_one_or_none()

            if existing:
                existing.encrypted_credentials = encrypted_credentials
                existing.credentials_metadata = credentials_metadata
                existing.status = INTEGRATION_STATUS_CONFIGURED
                existing.is_active = True
                existing.updated_by_user_id = user_id
                logger.info(f"Updated integration credentials for {tenant_id}/{integration_id}")
            else:
                existing = TenantIntegrationModel(
                    integration_id=integration_id,
                    encrypted_credentials=encrypted_credentials,
                    credentials_metadata=credentials_metadata,
                    status=INTEGRATION_STATUS_CONFIGURED,
                    is_active=True,
                    created_by_user_id=user_id,
                    updated_by_user_id=user_id,
                )
                session.add(existing)
                logger.info(f"Created integration credentials for {tenant_id}/{integration_id}")

            await session.commit()
            await session.refresh(existing)
            self._invalidate_integration_cache(tenant_id, integration_id)
            return existing

    async def delete_integration(
        self,
        *,
        tenant_id: str,
        integration_id: str,
        user_id: str,
    ) -> bool:
        """Soft-delete the active integration row. Returns False when absent."""
        if integration_id not in INTEGRATION_SPECS:
            supported = ", ".join(sorted(INTEGRATION_SPECS))
            raise ValueError(f"Unknown integration id {integration_id!r}. Supported integrations: {supported}")

        async with self._database_for_tenant(tenant_id) as db, db.async_session_factory() as session:
            result = await session.execute(
                sa.select(TenantIntegrationModel).where(
                    sa.and_(
                        TenantIntegrationModel.integration_id == integration_id,
                        TenantIntegrationModel.deleted_at.is_(None),
                    )
                )
            )
            existing = result.scalar_one_or_none()
            if existing is None:
                return False

            existing.deleted_at = sa.func.now()
            existing.is_active = False
            existing.updated_by_user_id = user_id
            await session.commit()
            self._invalidate_integration_cache(tenant_id, integration_id)
            logger.info(f"Soft-deleted integration {tenant_id}/{integration_id}")
            return True

    async def set_integration_probe_result(
        self,
        *,
        tenant_id: str,
        integration_id: str,
        status: str,
        last_test_error: str | None,
        tested_at: datetime | None = None,
    ) -> bool:
        """Record a connectivity probe result on the active integration row.

        Intended for the live-connection probe flow (PR-2). Returns False when
        no active integration row exists for the tenant.
        """
        if integration_id not in INTEGRATION_SPECS:
            supported = ", ".join(sorted(INTEGRATION_SPECS))
            raise ValueError(f"Unknown integration id {integration_id!r}. Supported integrations: {supported}")

        async with self._database_for_tenant(tenant_id) as db, db.async_session_factory() as session:
            result = await session.execute(
                sa.select(TenantIntegrationModel).where(
                    sa.and_(
                        TenantIntegrationModel.integration_id == integration_id,
                        TenantIntegrationModel.deleted_at.is_(None),
                    )
                )
            )
            existing = result.scalar_one_or_none()
            if existing is None:
                return False

            existing.status = status
            existing.last_tested_at = tested_at if tested_at is not None else sa.func.now()
            existing.last_test_error = last_test_error
            await session.commit()
            return True

    async def list_integration_status(self, tenant_id: str | None) -> list[IntegrationStatus]:
        """Return per-integration status (spec + tenant/platform field config)."""
        rows = await self._load_integration_rows(tenant_id) if tenant_id else {}

        statuses: list[IntegrationStatus] = []
        for integration_id in sorted(INTEGRATION_SPECS):
            spec = INTEGRATION_SPECS[integration_id]
            row = rows.get(integration_id)
            metadata = row.credentials_metadata if row else {}
            encrypted = row.encrypted_credentials if row else {}
            if not isinstance(metadata, dict):
                metadata = {}
            if not isinstance(encrypted, dict):
                encrypted = {}

            field_statuses: list[IntegrationFieldStatus] = []
            for field in spec.fields:
                field_meta = metadata.get(field.field_id) if isinstance(metadata.get(field.field_id), dict) else {}
                tenant_configured = bool(encrypted.get(field.field_id))
                last_four = field_meta.get("last_four") if tenant_configured else None
                field_statuses.append(
                    IntegrationFieldStatus(
                        field_id=field.field_id,
                        key_id=field.key_id,
                        display_name=field.display_name,
                        description=field.description,
                        tenant_configured=tenant_configured,
                        platform_configured=_platform_configured(field.key_id),
                        last_four=last_four if isinstance(last_four, str) else None,
                    )
                )

            statuses.append(
                IntegrationStatus(
                    integration_id=spec.integration_id,
                    display_name=spec.display_name,
                    category=spec.category,
                    description=spec.description,
                    status=row.status if row else INTEGRATION_STATUS_UNCONFIGURED,
                    is_active=bool(row.is_active) if row else False,
                    last_tested_at=row.last_tested_at if row else None,
                    last_test_error=row.last_test_error if row else None,
                    fields=tuple(field_statuses),
                )
            )
        return statuses

    async def _load_integration_rows(self, tenant_id: str) -> dict[str, TenantIntegrationModel]:
        """Load active, non-deleted integration rows keyed by integration id."""
        async with self._database_for_tenant(tenant_id) as db:
            try:
                async with db.async_session_factory() as session:
                    result = await session.execute(
                        sa.select(TenantIntegrationModel).where(
                            sa.and_(
                                TenantIntegrationModel.is_active,
                                TenantIntegrationModel.deleted_at.is_(None),
                            )
                        )
                    )
                    return {row.integration_id: row for row in result.scalars().all()}
            except ProgrammingError as exc:
                if sqlstate(exc) == PG_UNDEFINED_TABLE:
                    logger.debug(f"tenant_integrations table not found. No tenant integrations for {tenant_id}.")
                    return {}
                raise

    async def _get_tenant_key(self, tenant_id: str, key_id: str) -> str | None:
        cache_key = (tenant_id, key_id)
        cached = self._key_cache.get(cache_key)
        if cached is not None:
            value, expiry = cached
            if time.monotonic() < expiry:
                self._key_cache.move_to_end(cache_key)
                return value
            del self._key_cache[cache_key]

        key_value = await self._fetch_and_decrypt_tenant_key(tenant_id, key_id)
        if len(self._key_cache) >= _KEY_CACHE_MAX:
            self._key_cache.popitem(last=False)
        self._key_cache[cache_key] = (key_value, time.monotonic() + _KEY_CACHE_TTL)
        return key_value

    async def _fetch_and_decrypt_tenant_key(self, tenant_id: str, key_id: str) -> str | None:
        integration_id, field_id = integration_location_for_key_id(key_id)
        async with self._database_for_tenant(tenant_id) as db:
            try:
                async with db.async_session_factory() as session:
                    result = await session.execute(
                        sa.select(TenantIntegrationModel).where(
                            sa.and_(
                                TenantIntegrationModel.integration_id == integration_id,
                                TenantIntegrationModel.is_active,
                                TenantIntegrationModel.deleted_at.is_(None),
                            )
                        )
                    )
                    integration = result.scalar_one_or_none()
                    if integration is None:
                        return None

                    encrypted_credentials = integration.encrypted_credentials
                    if not isinstance(encrypted_credentials, dict):
                        return None
                    encrypted_value = encrypted_credentials.get(field_id)
                    if not encrypted_value:
                        # Field not configured at tenant level -> env fallback.
                        return None

                    try:
                        decrypted_key = self._get_encryption().decrypt(encrypted_value).strip()
                    except ValueError as exc:
                        logger.error(f"Cannot decrypt tenant integration credential for {tenant_id}/{key_id}: {exc}")
                        raise RuntimeError(
                            f"Tenant external API key for {tenant_id}/{key_id} could not be decrypted."
                        ) from exc
                    except (TypeError, RuntimeError) as exc:
                        logger.error(f"Failed to decrypt integration credential for {tenant_id}/{key_id}: {exc}")
                        raise RuntimeError(
                            f"Tenant external API key for {tenant_id}/{key_id} could not be decrypted."
                        ) from exc

                    if not decrypted_key:
                        raise RuntimeError(f"Tenant external API key for {tenant_id}/{key_id} is empty.")
                    return decrypted_key
            except ProgrammingError as exc:
                if sqlstate(exc) == PG_UNDEFINED_TABLE:
                    logger.debug(
                        f"tenant_integrations table not found. No tenant external API key available for "
                        f"{tenant_id}/{key_id}."
                    )
                    return None
                raise


@cache
def get_tenant_external_api_key_service() -> TenantExternalApiKeyService:
    return TenantExternalApiKeyService()


async def resolve_external_api_key(provider: str, tenant_id: str | None = None) -> str | None:
    return await get_tenant_external_api_key_service().resolve_api_key(tenant_id or _current_tenant(), provider)
