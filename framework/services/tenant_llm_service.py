"""Tenant-aware LLM configuration and API key management"""

from collections import OrderedDict
import contextlib
from functools import cache
import time
import uuid

import sqlalchemy as sa
from sqlalchemy.exc import ProgrammingError

from framework.database.connection import get_database, tenant_context
from framework.database.migration_models import LLMConfigurationModel
from framework.llm.utils import extract_provider
from framework.logging.enhanced_logger import get_logger
from framework.services.secrets_manager import SecretsManagerService
from framework.utils.datetime_utils import utc_now_naive
from framework.utils.encryption import get_encryption_service

logger = get_logger()

_CUSTOM_KEYS_CACHE_TTL = 60  # seconds
_KEY_CACHE_TTL = 30  # seconds — short TTL for decrypted API keys (security-sensitive)
_CUSTOM_KEYS_CACHE_MAX = 500
_KEY_CACHE_MAX = 1000


def _emit_cache_metric(cache_name: str, *, hit: bool) -> None:
    """Emit a hit/miss counter for a TenantLLMService internal cache layer.

    Fire-and-forget: any DataDog client failure is swallowed so tenant key
    resolution never fails due to observability plumbing. Used by the
    ``_custom_keys_cache`` and ``_key_cache`` read paths to give us
    per-layer hit-rate data in production, confirming the short TTLs
    (60s / 30s) are still earning their keep on agent chat traffic.
    """
    try:
        from framework.observability.metrics import MetricsClient

        outcome = "hit" if hit else "miss"
        MetricsClient.get().increment(
            "tenant_llm.cache",
            tags=[f"cache:{cache_name}", f"outcome:{outcome}"],
        )
    except Exception:  # noqa: BLE001 — fire-and-forget: a broken metrics client must never break tenant key resolution
        pass


class TenantLLMService:
    """Manages tenant-specific LLM configurations and API keys"""

    def __init__(self):
        self.secrets_manager = SecretsManagerService()
        self._encryption = None
        self._custom_keys_cache: OrderedDict[str, tuple[bool, float]] = OrderedDict()
        self._key_cache: OrderedDict[tuple[str, str], tuple[str | None, float]] = OrderedDict()

    def _get_encryption(self):
        """Lazy-load encryption service only when needed (for tenant keys)"""
        if self._encryption is None:
            try:
                self._encryption = get_encryption_service()
            except ValueError as e:
                logger.warning(f"Encryption service not available: {e}. Tenant-provided API keys will not work.")
                raise ValueError(
                    "ENCRYPTION_KEY environment variable must be set to use tenant-provided API keys. "
                    "Set ENCRYPTION_KEY to a 64-character hex string (32 bytes)."
                ) from e
        return self._encryption

    @contextlib.asynccontextmanager
    async def _database_for_tenant(self, tenant_id: str):
        """Resolve the tenant DB under the explicit tenant argument."""
        async with tenant_context(tenant_id):
            yield await get_database()

    async def get_api_key(self, tenant_id: str, provider: str) -> str | None:
        """
        Get API key for tenant and provider.

        Behavior depends on tenant's opt-in status:
        - If tenant uses custom keys: ONLY return tenant key (never fallback to platform-default)
        - If tenant uses platform-default keys: ONLY return platform-default key (never check database)

        Args:
            tenant_id: Tenant identifier
            provider: LLM provider (openai, anthropic, google, xai)

        Returns:
            API key string or None
        """
        # Check if tenant has opted in to use custom API keys
        uses_custom_keys = await self._tenant_uses_custom_keys(tenant_id)

        if uses_custom_keys:
            # Tenant opted in: ONLY use their custom key, never fallback
            tenant_key = await self._get_tenant_key(tenant_id, provider)
            if tenant_key:
                logger.debug(f"Using tenant custom key for {tenant_id}/{provider}")
                return tenant_key
            else:
                # Tenant opted in but key not found - this is an error condition
                logger.error(
                    f"Tenant {tenant_id} opted in to use custom keys but no key found for provider {provider}. "
                    "This should not happen - tenant must provide their own key."
                )
                return None
        else:
            # Tenant NOT opted in: ONLY use platform-default default key, skip database lookup
            try:
                default_key = await self.secrets_manager.get_api_key(provider)
            except ValueError:
                # Provider not in platform-default's managed set (e.g. cohere, voyage, bedrock) —
                # not an error, just means litellm should use its own env-var lookup.
                return None
            if default_key:
                logger.debug(f"Using default platform-default key for {tenant_id}/{provider}")
                return default_key
            else:
                logger.debug(f"No default platform-default API key available for provider {provider}")
                return None

    async def resolve_api_key(self, tenant_id: str | None, model: str) -> str | None:
        """
        Resolve the API key for a tenant + model string.

        Returns the key if found, None if no tenant or tenant uses platform-default keys.
        Raises RuntimeError if tenant opted into BYOK but has no key for the provider.
        """
        if not tenant_id:
            return None
        provider = extract_provider(model)
        api_key = await self.get_api_key(tenant_id, provider)
        if api_key:
            return api_key
        if await self._tenant_uses_custom_keys(tenant_id):
            raise RuntimeError(
                f"Tenant '{tenant_id}' is configured to use custom API keys but no key was found "
                f"for provider '{provider}'. Please configure your API key in Settings → LLM Configuration."
            )
        return None

    async def _tenant_uses_custom_keys(self, tenant_id: str) -> bool:
        """
        Check if tenant has opted in to use custom API keys.
        Results are cached for _CUSTOM_KEYS_CACHE_TTL seconds per tenant.
        """
        cached = self._custom_keys_cache.get(tenant_id)
        if cached is not None:
            result, expiry = cached
            if time.monotonic() < expiry:
                self._custom_keys_cache.move_to_end(tenant_id)
                _emit_cache_metric("custom_keys", hit=True)
                return result
            del self._custom_keys_cache[tenant_id]

        _emit_cache_metric("custom_keys", hit=False)
        async with self._database_for_tenant(tenant_id) as db:
            try:
                async with db.async_session_factory() as session:
                    result = await session.execute(
                        sa.select(LLMConfigurationModel)
                        .where(
                            sa.and_(
                                LLMConfigurationModel.key_source == "tenant",
                                LLMConfigurationModel.is_active,
                                LLMConfigurationModel.deleted_at.is_(None),
                            )
                        )
                        .limit(1)
                    )
                    has_keys = result.scalar_one_or_none() is not None
                    if len(self._custom_keys_cache) >= _CUSTOM_KEYS_CACHE_MAX:
                        self._custom_keys_cache.popitem(last=False)
                    self._custom_keys_cache[tenant_id] = (has_keys, time.monotonic() + _CUSTOM_KEYS_CACHE_TTL)
                    return has_keys

            except ProgrammingError as e:
                if "does not exist" in str(e):
                    # Same LRU bounding as the happy path above — without this the
                    # cache can grow past ``_CUSTOM_KEYS_CACHE_MAX`` on tenants
                    # whose configuration table hasn't been provisioned yet.
                    if len(self._custom_keys_cache) >= _CUSTOM_KEYS_CACHE_MAX:
                        self._custom_keys_cache.popitem(last=False)
                    self._custom_keys_cache[tenant_id] = (False, time.monotonic() + _CUSTOM_KEYS_CACHE_TTL)
                    return False
                raise
            except (ValueError, TypeError, RuntimeError, TimeoutError, OSError) as e:
                logger.warning(f"Error checking tenant custom keys for {tenant_id}: {e}. Defaulting to platform keys.")
                return False

    async def _set_tenant_uses_custom_keys_in_session(self, tenant_id: str, use_custom: bool, _session) -> None:
        """
        Set the tenant's opt-in flag for using custom API keys (within existing session).

        Args:
            tenant_id: Tenant identifier
            use_custom: True to use custom keys, False to use platform-default keys
            session: Database session (must be active)
        """

        logger.debug(f"Ignoring explicit opt-in flag set for {tenant_id} (use_custom={use_custom})")

    async def _get_tenant_key(self, tenant_id: str, provider: str) -> str | None:
        """Fetch and decrypt tenant API key from database.

        Results are cached for _KEY_CACHE_TTL seconds per (tenant_id, provider)
        to avoid redundant DB queries during multi-call agent chats.
        """
        cache_key = (tenant_id, provider)
        cached = self._key_cache.get(cache_key)
        if cached is not None:
            value, expiry = cached
            if time.monotonic() < expiry:
                self._key_cache.move_to_end(cache_key)
                _emit_cache_metric("tenant_key", hit=True)
                return value
            del self._key_cache[cache_key]

        _emit_cache_metric("tenant_key", hit=False)
        key_value = await self._fetch_and_decrypt_tenant_key(tenant_id, provider)
        if len(self._key_cache) >= _KEY_CACHE_MAX:
            self._key_cache.popitem(last=False)
        self._key_cache[cache_key] = (key_value, time.monotonic() + _KEY_CACHE_TTL)
        return key_value

    async def _fetch_and_decrypt_tenant_key(self, tenant_id: str, provider: str) -> str | None:
        """Fetch and decrypt tenant API key from database (uncached)."""
        async with self._database_for_tenant(tenant_id) as db:
            try:
                async with db.async_session_factory() as session:
                    result = await session.execute(
                        sa.select(LLMConfigurationModel).where(
                            sa.and_(
                                LLMConfigurationModel.provider == provider,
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

                    # Decrypt the API key - gracefully fall back to default keys if encryption unavailable
                    try:
                        return self._get_encryption().decrypt(config.encrypted_api_key)
                    except ValueError as e:
                        # Encryption not configured or decryption failed - fall back to default keys
                        logger.warning(
                            f"Cannot decrypt tenant API key for {tenant_id}/{provider}: {e}. "
                            "Falling back to default platform-default API keys."
                        )
                        return None
                    except (TypeError, RuntimeError) as e:
                        # Other decryption errors - log and fall back
                        logger.error(f"Failed to decrypt API key for {tenant_id}/{provider}: {e}")
                        return None
            except ProgrammingError as e:
                # Table doesn't exist yet - migration hasn't been run
                # This is fine, just fall back to default keys
                if "does not exist" in str(e) or "llm_configurations" in str(e).lower():
                    logger.debug(
                        f"llm_configurations table not found (migration may not be run). "
                        f"Falling back to default platform-default API keys for {tenant_id}/{provider}."
                    )
                    return None
                # Re-raise other database errors
                raise

    async def save_tenant_key(
        self, tenant_id: str, provider: str, api_key: str, user_id: str, model_preferences: dict | None = None
    ) -> LLMConfigurationModel:
        """
        Save or update tenant API key configuration.

        Automatically opts tenant in to use custom keys when saving their first key.

        Args:
            tenant_id: Tenant identifier
            provider: LLM provider
            api_key: API key to encrypt and store
            user_id: User ID for audit trail
            model_preferences: Optional model preferences dict

        Returns:
            LLMConfigurationModel instance
        """
        encrypted_key = self._get_encryption().encrypt(api_key)

        async with self._database_for_tenant(tenant_id) as db, db.async_session_factory() as session:
            result = await session.execute(
                sa.select(LLMConfigurationModel).where(
                    sa.and_(
                        LLMConfigurationModel.provider == provider,
                        LLMConfigurationModel.deleted_at.is_(None),
                    )
                )
            )
            existing = result.scalar_one_or_none()

            is_new_key = existing is None

            if existing:
                # Update existing
                existing.encrypted_api_key = encrypted_key
                existing.key_source = "tenant"
                existing.model_preferences = model_preferences
                existing.updated_by_user_id = user_id
                existing.is_active = True
                logger.info(f"Updated LLM config for {tenant_id}/{provider}")
            else:
                # Create new
                existing = LLMConfigurationModel(
                    uuid=str(uuid.uuid4()),
                    provider=provider,
                    encrypted_api_key=encrypted_key,
                    key_source="tenant",
                    model_preferences=model_preferences,
                    is_active=True,
                    created_by_user_id=user_id,
                    updated_by_user_id=user_id,
                )
                session.add(existing)
                logger.info(f"Created new LLM config for {tenant_id}/{provider}")

            # Auto-opt-in tenant to use custom keys when saving first key
            if is_new_key:
                try:
                    await self._set_tenant_uses_custom_keys_in_session(tenant_id, True, session)
                except (ValueError, TypeError, RuntimeError, TimeoutError, OSError) as e:
                    # Don't fail the save if we can't set the flag
                    logger.warning(f"Could not auto-opt-in tenant {tenant_id}: {e}")

            await session.commit()
            await session.refresh(existing)
            self._custom_keys_cache.pop(tenant_id, None)
            self._key_cache.pop((tenant_id, provider), None)
            return existing

    async def get_tenant_configurations(self, tenant_id: str) -> list[LLMConfigurationModel]:
        """
        Get all active LLM configurations for a tenant.

        Args:
            tenant_id: Tenant identifier

        Returns:
            List of LLMConfigurationModel instances
        """
        async with self._database_for_tenant(tenant_id) as db, db.async_session_factory() as session:
            result = await session.execute(
                sa.select(LLMConfigurationModel).where(
                    sa.and_(
                        LLMConfigurationModel.is_active,
                        LLMConfigurationModel.deleted_at.is_(None),
                    )
                )
            )
            return list(result.scalars().all())

    async def update_model_preferences(
        self,
        tenant_id: str,
        provider: str,
        model_preferences: dict | None,
        user_id: str,
    ) -> LLMConfigurationModel:
        """Update model preferences for an existing tenant LLM configuration."""
        normalized_provider = provider.strip().lower()
        async with self._database_for_tenant(tenant_id) as db, db.async_session_factory() as session:
            result = await session.execute(
                sa.select(LLMConfigurationModel).where(
                    sa.and_(
                        sa.func.lower(LLMConfigurationModel.provider) == normalized_provider,
                        LLMConfigurationModel.is_active,
                        LLMConfigurationModel.deleted_at.is_(None),
                    )
                )
            )
            config = result.scalar_one_or_none()
            if config is None:
                raise ValueError(f"LLM configuration not found for provider {provider!r}")

            config.model_preferences = model_preferences
            config.updated_by_user_id = user_id
            await session.commit()
            await session.refresh(config)
            self._key_cache.pop((tenant_id, config.provider), None)
            return config

    async def delete_tenant_key(self, tenant_id: str, config_uuid: str, user_id: str) -> bool:
        """
        Soft delete a tenant LLM configuration.

        Args:
            tenant_id: Tenant identifier
            config_uuid: Configuration UUID
            user_id: User ID for audit trail

        Returns:
            True if deleted, False if not found
        """
        async with self._database_for_tenant(tenant_id) as db, db.async_session_factory() as session:
            result = await session.execute(
                sa.select(LLMConfigurationModel).where(
                    sa.and_(
                        LLMConfigurationModel.uuid == config_uuid,
                        LLMConfigurationModel.deleted_at.is_(None),
                    )
                )
            )
            config = result.scalar_one_or_none()

            if not config:
                return False

            # Soft delete
            config.deleted_at = utc_now_naive()
            config.updated_by_user_id = user_id
            await session.commit()
            self._custom_keys_cache.pop(tenant_id, None)
            # Invalidate cached key for this tenant+provider; fall back to clearing all
            # entries for the tenant if the provider is unavailable on the model.
            provider = getattr(config, "provider", None)
            if provider:
                self._key_cache.pop((tenant_id, provider), None)
            else:
                # Preserve OrderedDict type so later ``.move_to_end`` /
                # ``.popitem(last=False)`` calls on ``_key_cache`` still work —
                # a plain dict comprehension would downgrade to ``dict``.
                stale_keys = [k for k in self._key_cache if k[0] == tenant_id]
                for k in stale_keys:
                    del self._key_cache[k]

            logger.info(f"Deleted LLM config {config_uuid} for {tenant_id}")
            return True


@cache
def get_tenant_llm_service() -> TenantLLMService:
    """Return the shared TenantLLMService singleton.

    ``functools.cache`` keeps a single instance per process so all callers
    share the same internal caches (BYOK status, decrypted keys, etc.).
    Tests that need a fresh instance can call
    ``get_tenant_llm_service.cache_clear()``.
    """
    return TenantLLMService()


async def resolve_tenant_api_key(tenant_id: str | None, model: str) -> str | None:
    """Resolve the tenant-specific API key for a model, if applicable.

    Returns None when no tenant-specific key applies (no tenant_id,
    non-BYOK tenant, or unsupported provider).  Raises RuntimeError
    when a BYOK tenant is missing a required provider key.
    """
    if not tenant_id:
        return None
    return await get_tenant_llm_service().resolve_api_key(tenant_id, model)
