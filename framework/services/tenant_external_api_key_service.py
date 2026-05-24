"""Tenant-scoped external API key overrides.

External tool keys use the same encrypted, tenant-database storage as BYO LLM
keys, but their runtime policy is simpler: use a tenant key when present,
otherwise fall back to the platform environment key. Once a tenant key row
exists, decryption failures fail closed instead of silently crossing over to
platform credentials.
"""

from collections import OrderedDict
import contextlib
from dataclasses import dataclass
from functools import cache
import hashlib
import os
import time
import uuid

import sqlalchemy as sa
from sqlalchemy.exc import ProgrammingError

from framework.context.tool_context import get_tenant_id
from framework.database._sqlstate import PG_UNDEFINED_TABLE, sqlstate
from framework.database.connection import get_current_tenant, get_database, tenant_context
from framework.database.migration_models import LLMConfigurationModel
from framework.logging.enhanced_logger import get_logger
from framework.utils.encryption import get_encryption_service

logger = get_logger()

_KEY_CACHE_TTL = 30
_KEY_CACHE_MAX = 1000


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


def _platform_api_key(provider: str) -> str | None:
    spec = EXTERNAL_API_KEY_PROVIDERS[provider]
    for env_var in spec.env_vars:
        value = os.getenv(env_var)
        if value and value.strip():
            return value.strip()
    return None


def _current_tenant() -> str | None:
    return get_tenant_id() or get_current_tenant()


class TenantExternalApiKeyService:
    """Resolve and store tenant overrides for non-LLM provider API keys."""

    def __init__(self) -> None:
        self._encryption = None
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

    def invalidate_tenant_cache(self, tenant_id: str, provider: str | None = None) -> None:
        stale_keys = [
            cache_key
            for cache_key in self._key_cache
            if cache_key[0] == tenant_id and (provider is None or cache_key[1] == provider)
        ]
        for cache_key in stale_keys:
            del self._key_cache[cache_key]

    async def resolve_api_key(self, tenant_id: str | None, provider: str) -> str | None:
        """Return tenant override key, else the platform environment key when no tenant row exists."""
        normalized_provider = normalize_external_api_key_provider(provider)
        if tenant_id:
            tenant_key = await self._get_tenant_key(tenant_id, normalized_provider)
            if tenant_key:
                logger.debug(f"Using tenant external API key for {tenant_id}/{normalized_provider}")
                return tenant_key
        return _platform_api_key(normalized_provider)

    async def save_tenant_key(
        self,
        *,
        tenant_id: str,
        provider: str,
        api_key: str,
        user_id: str,
    ) -> LLMConfigurationModel:
        normalized_provider = normalize_external_api_key_provider(provider)
        normalized_api_key = api_key.strip()
        if not normalized_api_key:
            raise ValueError("API key cannot be empty.")
        encrypted_key = self._get_encryption().encrypt(normalized_api_key)
        key_last_four, key_fingerprint = self._key_metadata(normalized_api_key)

        async with self._database_for_tenant(tenant_id) as db, db.async_session_factory() as session:
            result = await session.execute(
                sa.select(LLMConfigurationModel).where(
                    sa.and_(
                        sa.func.lower(LLMConfigurationModel.provider) == normalized_provider,
                        LLMConfigurationModel.deleted_at.is_(None),
                    )
                )
            )
            existing = result.scalar_one_or_none()

            if existing:
                existing.encrypted_api_key = encrypted_key
                existing.key_source = "tenant"
                existing.model_preferences = None
                existing.allowed_models = []
                existing.default_models = {}
                existing.key_last_four = key_last_four
                existing.key_fingerprint = key_fingerprint
                existing.updated_by_user_id = user_id
                existing.is_active = True
                existing.provider = normalized_provider
                logger.info(f"Updated external API key config for {tenant_id}/{normalized_provider}")
            else:
                existing = LLMConfigurationModel(
                    uuid=str(uuid.uuid4()),
                    provider=normalized_provider,
                    encrypted_api_key=encrypted_key,
                    key_source="tenant",
                    model_preferences=None,
                    allowed_models=[],
                    default_models={},
                    key_last_four=key_last_four,
                    key_fingerprint=key_fingerprint,
                    is_active=True,
                    created_by_user_id=user_id,
                    updated_by_user_id=user_id,
                )
                session.add(existing)
                logger.info(f"Created external API key config for {tenant_id}/{normalized_provider}")

            await session.commit()
            await session.refresh(existing)
            self.invalidate_tenant_cache(tenant_id, normalized_provider)
            return existing

    async def _get_tenant_key(self, tenant_id: str, provider: str) -> str | None:
        cache_key = (tenant_id, provider)
        cached = self._key_cache.get(cache_key)
        if cached is not None:
            value, expiry = cached
            if time.monotonic() < expiry:
                self._key_cache.move_to_end(cache_key)
                return value
            del self._key_cache[cache_key]

        key_value = await self._fetch_and_decrypt_tenant_key(tenant_id, provider)
        if len(self._key_cache) >= _KEY_CACHE_MAX:
            self._key_cache.popitem(last=False)
        self._key_cache[cache_key] = (key_value, time.monotonic() + _KEY_CACHE_TTL)
        return key_value

    async def _fetch_and_decrypt_tenant_key(self, tenant_id: str, provider: str) -> str | None:
        async with self._database_for_tenant(tenant_id) as db:
            try:
                async with db.async_session_factory() as session:
                    result = await session.execute(
                        sa.select(LLMConfigurationModel).where(
                            sa.and_(
                                sa.func.lower(LLMConfigurationModel.provider) == provider,
                                LLMConfigurationModel.is_active,
                                LLMConfigurationModel.key_source == "tenant",
                                LLMConfigurationModel.encrypted_api_key.isnot(None),
                                LLMConfigurationModel.deleted_at.is_(None),
                            )
                        )
                    )
                    config = result.scalar_one_or_none()
                    if not config or not config.encrypted_api_key:
                        return None

                    try:
                        decrypted_key = self._get_encryption().decrypt(config.encrypted_api_key).strip()
                    except ValueError as exc:
                        logger.error(f"Cannot decrypt tenant external API key for {tenant_id}/{provider}: {exc}")
                        raise RuntimeError(
                            f"Tenant external API key for {tenant_id}/{provider} could not be decrypted."
                        ) from exc
                    except (TypeError, RuntimeError) as exc:
                        logger.error(f"Failed to decrypt external API key for {tenant_id}/{provider}: {exc}")
                        raise RuntimeError(
                            f"Tenant external API key for {tenant_id}/{provider} could not be decrypted."
                        ) from exc

                    if not decrypted_key:
                        raise RuntimeError(f"Tenant external API key for {tenant_id}/{provider} is empty.")
                    return decrypted_key
            except ProgrammingError as exc:
                if sqlstate(exc) == PG_UNDEFINED_TABLE:
                    logger.debug(
                        f"llm_configurations table not found. No tenant external API key available for "
                        f"{tenant_id}/{provider}."
                    )
                    return None
                raise


@cache
def get_tenant_external_api_key_service() -> TenantExternalApiKeyService:
    return TenantExternalApiKeyService()


async def resolve_external_api_key(provider: str, tenant_id: str | None = None) -> str | None:
    return await get_tenant_external_api_key_service().resolve_api_key(tenant_id or _current_tenant(), provider)
