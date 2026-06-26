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
from framework.integrations.manifests import (
    EXTERNAL_API_KEY_PROVIDERS,
    INTEGRATION_SPECS,
    ExternalApiKeyProvider,
    IntegrationField,
    IntegrationSpec,
    get_external_api_key_provider_options,
    get_integration_specs,
    integration_key_ids_for_provider,
    integration_location_for_key_id,
    is_external_api_key_provider,
    key_id_for_field,
    normalize_external_api_key_provider,
)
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

__all__ = (
    "EXTERNAL_API_KEY_PROVIDERS",
    "INTEGRATION_SPECS",
    "INTEGRATION_STATUS_CONFIGURED",
    "INTEGRATION_STATUS_CONNECTED",
    "INTEGRATION_STATUS_ERROR",
    "INTEGRATION_STATUS_UNCONFIGURED",
    "ExternalApiKeyProvider",
    "IntegrationField",
    "IntegrationFieldStatus",
    "IntegrationSpec",
    "IntegrationStatus",
    "TenantExternalApiKeyService",
    "get_external_api_key_provider_options",
    "get_integration_specs",
    "get_tenant_external_api_key_service",
    "integration_location_for_key_id",
    "is_external_api_key_provider",
    "key_id_for_field",
    "normalize_external_api_key_provider",
    "resolve_external_api_key",
)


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
        for key_id in integration_key_ids_for_provider(integration_id):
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
