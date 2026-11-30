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
import os
import time
from typing import cast
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from framework.context.tool_context import get_tenant_id
from framework.database._sqlstate import PG_UNDEFINED_TABLE, sqlstate
from framework.database.connection import (
    get_database,
    require_matching_tenant_identity,
    resolved_tenant_name,
    tenant_context,
)
from framework.database.migration_models import TenantIntegrationModel
from framework.identity.principal import AuthenticatedPrincipal
from framework.integrations.credentials import (
    CredentialFallbackPolicy,
    CredentialKind,
    CredentialSource,
    ResolvedCredential,
)
from framework.integrations.manifests import (
    EXTERNAL_API_KEY_PROVIDERS,
    INTEGRATION_SPECS,
    IntegrationField,
    IntegrationManifest,
    integration_key_ids_for_provider,
    integration_location_for_key_id,
    is_external_api_key_provider,
    key_id_for_field,
    normalize_external_api_key_provider,
)
from framework.logging.enhanced_logger import get_logger
from framework.security.fingerprints import credential_fingerprint
from framework.security.redaction import redact_text
from framework.services.admin_audit_log_service import record_audit_event_in_session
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
    "IntegrationField",
    "IntegrationFieldStatus",
    "IntegrationStatus",
    "TenantExternalApiKeyService",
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


def _platform_api_key_with_env_var(key_id: str) -> tuple[str, str] | None:
    spec = EXTERNAL_API_KEY_PROVIDERS[key_id]
    for env_var in spec.env_vars:
        value = os.getenv(env_var)
        if value and value.strip():
            return value.strip(), env_var
    return None


def _platform_api_key(key_id: str) -> str | None:
    resolved = _platform_api_key_with_env_var(key_id)
    if resolved is None:
        return None
    return resolved[0]


def _platform_configured(key_id: str) -> bool:
    return _platform_api_key(key_id) is not None


def _current_tenant() -> str | None:
    return get_tenant_id() or resolved_tenant_name()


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
        require_matching_tenant_identity(tenant_id)
        async with tenant_context(tenant_id):
            yield await get_database()

    @staticmethod
    def _key_metadata(api_key: str) -> tuple[str, str]:
        stripped = api_key.strip()
        return stripped[-4:] if len(stripped) >= 4 else stripped, credential_fingerprint(stripped)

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

    @staticmethod
    def _require_external_api_key_integration(integration_id: str) -> IntegrationManifest:
        spec = INTEGRATION_SPECS.get(integration_id)
        if spec is None:
            supported = ", ".join(sorted(INTEGRATION_SPECS))
            raise ValueError(f"Unknown integration id {integration_id!r}. Supported integrations: {supported}")
        if not spec.uses_external_api_keys:
            raise ValueError(f"Integration {integration_id!r} does not use tenant external API key storage.")
        return spec

    @staticmethod
    def _log_decryption_failure(
        *,
        tenant_id: str,
        integration_id: str,
        field_id: str,
        exc: Exception,
    ) -> None:
        logger.error(
            "Tenant integration credential decryption failed",
            event="tenant_external_api_key.decrypt_failed",
            data={
                "tenant_id": tenant_id,
                "integration_id": integration_id,
                "field_id": field_id,
                "error_type": type(exc).__name__,
                "error_message": redact_text(str(exc), max_chars=512),
            },
            exc_info=True,
        )

    @staticmethod
    def _api_key_resolution(
        key_id: str,
        *,
        source: CredentialSource,
        secret_value: str | None = None,
        platform_env_var: str | None = None,
    ) -> ResolvedCredential:
        integration_id, field_id = integration_location_for_key_id(key_id)
        return ResolvedCredential(
            kind=CredentialKind.API_KEY,
            provider_id=key_id,
            integration_id=integration_id,
            field_id=field_id,
            source=source,
            fallback_policy=CredentialFallbackPolicy.TENANT_THEN_PLATFORM,
            platform_env_var=platform_env_var,
            secret_value=secret_value,
        )

    async def resolve_api_key_credential(self, tenant_id: str | None, provider: str) -> ResolvedCredential:
        """Resolve an API-key credential with explicit source metadata.

        The policy is tenant-first, then platform environment fallback. Missing
        tenant rows or missing tenant fields fall through to the platform. A
        present tenant field that cannot be decrypted or is malformed fails
        closed by raising ``RuntimeError`` instead of crossing over to platform
        credentials.
        """
        key_id = normalize_external_api_key_provider(provider)
        if tenant_id:
            tenant_key = await self._get_tenant_key(tenant_id, key_id)
            if tenant_key:
                logger.debug(
                    "Using tenant external API key",
                    event="tenant_external_api_key.resolved",
                )
                return self._api_key_resolution(
                    key_id,
                    source=CredentialSource.TENANT,
                    secret_value=tenant_key,
                )

        platform_key = _platform_api_key_with_env_var(key_id)
        if platform_key is not None:
            value, env_var = platform_key
            return self._api_key_resolution(
                key_id,
                source=CredentialSource.PLATFORM,
                platform_env_var=env_var,
                secret_value=value,
            )

        return self._api_key_resolution(key_id, source=CredentialSource.MISSING)

    async def resolve_api_key(self, tenant_id: str | None, provider: str) -> str | None:
        """Return tenant override key, else the platform environment key.

        ``provider`` is the underlying key id (or an alias). Resolution falls
        back to the platform env key when no tenant credential exists for the
        field; a present-but-undecryptable credential fails closed.
        """
        return (await self.resolve_api_key_credential(tenant_id, provider)).secret_value

    async def save_integration_credentials(
        self,
        *,
        tenant_id: str,
        integration_id: str,
        credentials: dict[str, str],
        user_id: str,
        audit_principal: AuthenticatedPrincipal | None = None,
    ) -> TenantIntegrationModel:
        """Replace the active integration row's credentials.

        ``credentials`` maps each provided field id to its plaintext value. The
        integration id and every field id are validated against the spec, values
        must be non-empty, and the whole credential set replaces the active row's
        ``encrypted_credentials`` / ``credentials_metadata`` (the row is upserted
        when absent). Cache entries for every underlying key id of the
        integration are invalidated.
        """
        spec = self._require_external_api_key_integration(integration_id)
        if not credentials:
            raise ValueError(f"No credentials provided for integration {integration_id!r}.")

        valid_field_ids = {field.field_id for field in spec.fields}
        return await self.save_credentials(
            tenant_id=tenant_id,
            integration_id=integration_id,
            credentials=credentials,
            valid_field_ids=valid_field_ids,
            user_id=user_id,
            audit_principal=audit_principal,
            cache_key_ids=integration_key_ids_for_provider(integration_id),
        )

    async def save_credentials(
        self,
        *,
        tenant_id: str,
        integration_id: str,
        credentials: dict[str, str],
        valid_field_ids: set[str],
        user_id: str,
        cache_key_ids: tuple[str, ...] = (),
        session: AsyncSession | None = None,
        audit_principal: AuthenticatedPrincipal | None = None,
    ) -> TenantIntegrationModel:
        """Persist encrypted credentials for a validated integration descriptor.

        First-party manifests and tenant-defined API integrations share this
        storage primitive. Callers remain responsible for validating the
        integration id and its allowed field ids before invoking it.
        """
        if audit_principal is not None and (
            audit_principal.tenant_name != tenant_id or audit_principal.user_id != user_id
        ):
            raise ValueError("Credential audit principal does not match the requested actor and tenant")
        if not credentials:
            raise ValueError(f"No credentials provided for integration {integration_id!r}.")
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

        async def persist(write_session: AsyncSession) -> TenantIntegrationModel:
            result = await write_session.execute(
                sa.select(TenantIntegrationModel).where(
                    sa.and_(
                        TenantIntegrationModel.integration_id == integration_id,
                        TenantIntegrationModel.deleted_at.is_(None),
                    )
                )
            )
            existing = result.scalar_one_or_none()
            before = (
                None
                if existing is None or audit_principal is None
                else {
                    "configured": existing.is_active,
                    "field_ids": sorted(existing.encrypted_credentials),
                }
            )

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
                write_session.add(existing)
                logger.info(f"Created integration credentials for {tenant_id}/{integration_id}")
            if audit_principal is not None:
                await record_audit_event_in_session(
                    write_session,
                    tenant_name=tenant_id,
                    actor_user_id=user_id,
                    actor_principal_kind=audit_principal.principal_kind,
                    action="integration.credentials.replace",
                    resource_type="integration",
                    resource_id=integration_id,
                    before=before,
                    after={"configured": True, "field_ids": sorted(credentials)},
                )
            return existing

        if session is not None:
            existing = await persist(session)
        else:
            async with self._database_for_tenant(tenant_id) as db, db.async_session_factory() as write_session:
                existing = await persist(write_session)
                await write_session.commit()
                await write_session.refresh(existing)
        for key_id in cache_key_ids:
            self.invalidate_tenant_cache(tenant_id, key_id)
        return existing

    async def resolve_stored_credential(
        self,
        *,
        tenant_id: str,
        integration_id: str,
        field_id: str,
    ) -> str | None:
        """Resolve one tenant-only credential without platform fallback."""
        async with self._database_for_tenant(tenant_id) as db, db.async_session_factory() as session:
            result = await session.execute(
                sa.select(TenantIntegrationModel.encrypted_credentials).where(
                    TenantIntegrationModel.integration_id == integration_id,
                    TenantIntegrationModel.deleted_at.is_(None),
                    TenantIntegrationModel.is_active.is_(True),
                )
            )
            encrypted = result.scalar_one_or_none()
        if encrypted is None or field_id not in encrypted:
            return None
        ciphertext = encrypted[field_id]
        if not isinstance(ciphertext, str) or not ciphertext:
            raise RuntimeError(f"Stored credential {integration_id!r}.{field_id!r} is malformed")
        try:
            value = self._get_encryption().decrypt(ciphertext)
        except Exception as exc:
            self._log_decryption_failure(
                tenant_id=tenant_id,
                integration_id=integration_id,
                field_id=field_id,
                exc=exc,
            )
            raise RuntimeError(f"Stored credential {integration_id!r}.{field_id!r} could not be decrypted") from exc
        if not isinstance(value, str) or not value:
            raise RuntimeError(f"Stored credential {integration_id!r}.{field_id!r} is malformed")
        return value

    async def delete_integration(
        self,
        *,
        tenant_id: str,
        integration_id: str,
        user_id: str,
        audit_principal: AuthenticatedPrincipal | None = None,
    ) -> bool:
        """Soft-delete the active integration row. Returns False when absent."""
        if audit_principal is not None and (
            audit_principal.tenant_name != tenant_id or audit_principal.user_id != user_id
        ):
            raise ValueError("Credential audit principal does not match the requested actor and tenant")
        self._require_external_api_key_integration(integration_id)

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

            before = {"configured": existing.is_active, "field_ids": sorted(existing.encrypted_credentials)}
            existing.deleted_at = sa.func.now()
            existing.is_active = False
            existing.updated_by_user_id = user_id
            if audit_principal is not None:
                await record_audit_event_in_session(
                    session,
                    tenant_name=tenant_id,
                    actor_user_id=user_id,
                    actor_principal_kind=audit_principal.principal_kind,
                    action="integration.credentials.delete",
                    resource_type="integration",
                    resource_id=integration_id,
                    before=before,
                    after={"configured": False, "deleted": True},
                )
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
        if integration_id.startswith("custom_api:"):
            # Custom APIs store credentials under their immutable UUID, not a
            # first-party manifest id. Never accept an arbitrary storage key.
            custom_id = integration_id.removeprefix("custom_api:")
            if str(UUID(custom_id)) != custom_id:
                raise ValueError("Custom API integration id must contain a canonical UUID")
        else:
            self._require_external_api_key_integration(integration_id)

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
                encrypted_value = encrypted.get(field.field_id)
                tenant_configured = isinstance(encrypted_value, str) and bool(encrypted_value.strip())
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
                    return {cast(str, row.integration_id): row for row in result.scalars().all()}
            except ProgrammingError as exc:
                if sqlstate(exc) == PG_UNDEFINED_TABLE:
                    logger.debug(
                        "tenant_integrations table not found. No tenant integrations available.",
                        event="tenant_external_api_key.table_missing",
                    )
                    return {}
                raise

    async def _get_tenant_key(self, tenant_id: str, key_id: str) -> str | None:
        require_matching_tenant_identity(tenant_id)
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
                        logger.error(
                            "Malformed tenant integration credential row: encrypted_credentials is not an object",
                            event="tenant_external_api_key.malformed_storage",
                        )
                        raise RuntimeError(
                            f"Tenant external API key for {tenant_id}/{key_id} has malformed credential storage."
                        )
                    if field_id not in encrypted_credentials:
                        # Field not configured at tenant level -> env fallback.
                        return None
                    encrypted_value = encrypted_credentials[field_id]
                    if not isinstance(encrypted_value, str) or not encrypted_value.strip():
                        logger.error(
                            "Malformed tenant integration credential row: field does not contain encrypted text",
                            event="tenant_external_api_key.malformed_storage",
                        )
                        raise RuntimeError(
                            f"Tenant external API key for {tenant_id}/{key_id} has malformed credential storage."
                        )

                    try:
                        decrypted_key = self._get_encryption().decrypt(encrypted_value).strip()
                    except ValueError as exc:
                        self._log_decryption_failure(
                            tenant_id=tenant_id,
                            integration_id=integration_id,
                            field_id=field_id,
                            exc=exc,
                        )
                        raise RuntimeError(
                            f"Tenant external API key for {tenant_id}/{key_id} could not be decrypted."
                        ) from exc
                    except (TypeError, RuntimeError) as exc:
                        self._log_decryption_failure(
                            tenant_id=tenant_id,
                            integration_id=integration_id,
                            field_id=field_id,
                            exc=exc,
                        )
                        raise RuntimeError(
                            f"Tenant external API key for {tenant_id}/{key_id} could not be decrypted."
                        ) from exc

                    if not decrypted_key:
                        raise RuntimeError(f"Tenant external API key for {tenant_id}/{key_id} is empty.")
                    return decrypted_key
            except ProgrammingError as exc:
                if sqlstate(exc) == PG_UNDEFINED_TABLE:
                    logger.debug(
                        "tenant_integrations table not found. No tenant external API key available.",
                        event="tenant_external_api_key.table_missing",
                    )
                    return None
                raise


@cache
def get_tenant_external_api_key_service() -> TenantExternalApiKeyService:
    return TenantExternalApiKeyService()


async def resolve_external_api_key(provider: str, tenant_id: str | None = None) -> str | None:
    return await get_tenant_external_api_key_service().resolve_api_key(tenant_id or _current_tenant(), provider)


async def resolve_integration_credentials(
    integration_id: str,
    *,
    tenant_id: str | None = None,
) -> dict[str, str]:
    """Resolve plaintext credential fields for one integration.

    Returns ``field_id -> value`` for every configured field in the integration
    spec. Required fields without a tenant or platform value are omitted.
    """
    spec = INTEGRATION_SPECS.get(integration_id)
    if spec is None:
        supported = ", ".join(sorted(INTEGRATION_SPECS))
        raise ValueError(f"Unknown integration id {integration_id!r}. Supported integrations: {supported}")

    effective_tenant_id = tenant_id if tenant_id is not None else _current_tenant()
    service = get_tenant_external_api_key_service()
    resolved: dict[str, str] = {}
    for field in spec.fields:
        value = await service.resolve_api_key(effective_tenant_id, field.key_id)
        if value:
            resolved[field.field_id] = value
        elif field.default is not None:
            resolved[field.field_id] = field.default
    return resolved
