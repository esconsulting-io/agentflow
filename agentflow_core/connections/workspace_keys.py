"""Workspace API-key connections: the keys research, video and web search providers are called with.

An API-key provider is an ``IntegrationManifest`` whose ``credential_mode`` is ``"external_api_key"``; its
``fields`` name the values a key consists of (Reddit has three). A workspace holds at most two connections per
provider, both owned by the workspace:

* ``workspace``: a key an admin saved, sealed to its row. Saving one makes it the provider's default.
* ``platform``: a reference to the deployment's own key, read from the field's environment variables when used.
  Tenant convergence adds it for every provider whose platform key is configured and removes it when the key is
  withdrawn. It is the default only while the workspace has no key of its own.

A tool uses the provider's default connection and nothing else: a workspace without a usable default has no key
for the provider. Tenant-defined custom APIs keep their single key in a ``workspace`` connection under the
provider id ``custom_api:<uuid>``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
import json
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.config import environment as envvars
from agentflow_core.connections.key_provider import ConnectionSecretDecryptionError
from agentflow_core.connections.store import (
    WORKSPACE_PLATFORM_ACCOUNT,
    WORKSPACE_STORED_ACCOUNT,
    ConnectionRecord,
    converge_platform_connections,
    default_workspace_connections,
    delete_stored_workspace_connection,
    open_connection_secret,
    record_workspace_connection_check,
    save_workspace_secret,
    stored_workspace_connection,
    workspace_connections,
)
from agentflow_core.context.tool_context import get_tenant_id
from agentflow_core.database.admin_audit_store import record_audit_event_in_session
from agentflow_core.database.connection import (
    get_current_tenant,
    get_database,
    require_matching_tenant_identity,
    resolved_tenant_name,
    tenant_context,
)
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.provider_catalog.integrations import (
    INTEGRATION_MANIFESTS,
    IntegrationField,
    IntegrationManifest,
    integration_location_for_key_id,
    normalize_external_api_key_provider,
)
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.utils.db_session import session_scope

logger = get_logger()

INTEGRATION_STATUS_UNCONFIGURED = "unconfigured"
INTEGRATION_STATUS_CONFIGURED = "configured"
INTEGRATION_STATUS_CONNECTED = "connected"
INTEGRATION_STATUS_ERROR = "error"

PLATFORM_KEY_CREATOR = "agentflow:platform"
PROBE_FAILED_ERROR_CODE = "probe_failed"
CUSTOM_API_KEY_FIELD = "api_key"

ApiKeySource = Literal["tenant", "platform"]
ApiKeyUnavailableReason = Literal[
    "not_configured",
    "needs_reentry",
    "disabled",
    "restricted",
    "platform_key_missing",
]


class WorkspaceApiKeyUnavailable(Exception):
    """The workspace has no usable key for a provider."""

    def __init__(self, provider_id: str, reason: ApiKeyUnavailableReason, message: str) -> None:
        super().__init__(message)
        self.provider_id = provider_id
        self.reason = reason


@dataclass(frozen=True, slots=True)
class WorkspaceApiKey:
    """The values of the key a provider is called with, and whether the workspace or the platform supplies it."""

    provider_id: str
    connection_id: str
    source: ApiKeySource
    fields: Mapping[str, str] = field(repr=False)

    def value(self, field_id: str) -> str:
        if field_id not in self.fields:
            raise KeyError(f"{self.provider_id} key has no field {field_id!r}")
        return self.fields[field_id]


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
    """One manifest's key state for the workspace: which connection is the default, and the stored key's checks.

    ``source`` names the default connection (``none`` when the provider has no usable key); ``status``,
    ``last_tested_at`` and ``last_test_error`` describe the workspace's own stored key.
    """

    integration_id: str
    display_name: str
    category: str
    description: str
    configured: bool
    source: Literal["tenant", "platform", "none"]
    status: str
    is_active: bool
    last_tested_at: datetime | None
    last_test_error: str | None
    fields: tuple[IntegrationFieldStatus, ...]


def api_key_manifests() -> tuple[IntegrationManifest, ...]:
    """Every registered API-key provider manifest, by provider id."""
    return tuple(
        INTEGRATION_MANIFESTS[provider_id]
        for provider_id in sorted(INTEGRATION_MANIFESTS)
        if INTEGRATION_MANIFESTS[provider_id].uses_external_api_keys
    )


def api_key_manifest(provider_id: str) -> IntegrationManifest:
    manifest = INTEGRATION_MANIFESTS.get(provider_id)
    if manifest is None or not manifest.uses_external_api_keys:
        supported = ", ".join(item.provider_id for item in api_key_manifests())
        raise ValueError(f"{provider_id!r} is not an API-key integration. API-key integrations: {supported}")
    return manifest


def _platform_field_value(spec_field: IntegrationField) -> str | None:
    for env_var in spec_field.env_vars:
        value = envvars.read_env(env_var)
        if value and value.strip():
            return value.strip()
    return None


def platform_key_fields(manifest: IntegrationManifest) -> dict[str, str] | None:
    """The deployment's key for a provider, or ``None`` when a required field has no platform value."""
    fields: dict[str, str] = {}
    for spec_field in manifest.fields:
        value = _platform_field_value(spec_field)
        if value is None:
            if spec_field.required:
                return None
            if spec_field.default is not None:
                fields[spec_field.field_id] = spec_field.default
            continue
        fields[spec_field.field_id] = value
    return fields


def _secret_bytes(fields: Mapping[str, str]) -> bytes:
    return json.dumps({"fields": dict(fields)}, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _secret_fields(record: ConnectionRecord) -> dict[str, str]:
    payload = json.loads(open_connection_secret(record))
    if not isinstance(payload, dict) or set(payload) != {"fields"} or not isinstance(payload["fields"], dict):
        raise ValueError(f"Stored key of {record.provider_id!r} is malformed")
    fields = payload["fields"]
    if not fields or not all(
        isinstance(key, str) and isinstance(value, str) and value for key, value in fields.items()
    ):
        raise ValueError(f"Stored key of {record.provider_id!r} is malformed")
    return dict(fields)


def _key_fields(provider_id: str) -> tuple[tuple[str, ...], frozenset[str]]:
    """The field ids a provider's key may hold and those it must hold."""
    if provider_id.startswith("custom_api:"):
        return (CUSTOM_API_KEY_FIELD,), frozenset({CUSTOM_API_KEY_FIELD})
    manifest = api_key_manifest(provider_id)
    return (
        tuple(spec_field.field_id for spec_field in manifest.fields),
        frozenset(spec_field.field_id for spec_field in manifest.fields if spec_field.required),
    )


def _validated_key(provider_id: str, fields: Mapping[str, str]) -> dict[str, str]:
    allowed, required = _key_fields(provider_id)
    if not fields:
        raise ValueError(f"No credentials provided for integration {provider_id!r}.")
    unknown = sorted(set(fields) - set(allowed))
    if unknown:
        raise ValueError(f"Integration {provider_id!r} has no field(s) {unknown}. Allowed fields: {', '.join(allowed)}")
    values: dict[str, str] = {}
    for field_id, raw_value in fields.items():
        if not isinstance(raw_value, str) or not raw_value.strip():
            raise ValueError(f"Credential value for {provider_id!r}.{field_id!r} cannot be empty.")
        value = raw_value.strip()
        if "\r" in value or "\n" in value:
            raise ValueError(f"Credential value for {provider_id!r}.{field_id!r} must not contain line breaks.")
        values[field_id] = value
    missing = sorted(required - set(values))
    if missing:
        raise ValueError(f"Integration {provider_id!r} requires non-empty value(s) for: {', '.join(missing)}")
    return values


async def _audit_key_change(
    session: AsyncSession,
    *,
    audit_principal: AuthenticatedPrincipal,
    provider_id: str,
    action: str,
    before: dict[str, object] | None,
    after: dict[str, object],
) -> None:
    tenant = get_current_tenant()
    if audit_principal.tenant_name != tenant:
        raise ValueError("Credential audit principal does not match the workspace being changed")
    await record_audit_event_in_session(
        session,
        tenant_name=audit_principal.tenant_name,
        actor_user_id=audit_principal.user_id,
        actor_principal_kind=audit_principal.principal_kind,
        action=action,
        resource_type="integration",
        resource_id=provider_id,
        before=before,
        after=after,
    )


def _audit_state(record: ConnectionRecord | None) -> dict[str, object] | None:
    if record is None:
        return None
    return {"configured": record.status == "active", "field_ids": sorted(record.secret_hints or {})}


async def save_workspace_api_key(
    session: AsyncSession,
    *,
    provider_id: str,
    fields: Mapping[str, str],
    saved_by: str,
    audit_principal: AuthenticatedPrincipal | None,
) -> ConnectionRecord:
    """Store the workspace's own key for a provider (every required field) and make it the default.

    ``audit_principal`` records ``integration.credentials.replace`` in the same transaction; it is ``None`` only for
    a caller that audits the change itself. Callers commit.
    """
    values = _validated_key(provider_id, fields)
    if audit_principal is not None and audit_principal.user_id != saved_by:
        raise ValueError("Credential audit principal does not match the requested actor")
    before = _audit_state(await stored_workspace_connection(session, provider_id=provider_id, lock=True))
    record = await save_workspace_secret(
        session,
        provider_id=provider_id,
        auth_method="api_key",
        label="Workspace key",
        secret=_secret_bytes(values),
        secret_hints={field_id: value[-4:] for field_id, value in values.items()},
        saved_by=saved_by,
    )
    if audit_principal is not None:
        await _audit_key_change(
            session,
            audit_principal=audit_principal,
            provider_id=provider_id,
            action="integration.credentials.replace",
            before=before,
            after={"configured": True, "field_ids": sorted(values)},
        )
    return record


async def delete_workspace_api_key(
    session: AsyncSession, *, provider_id: str, audit_principal: AuthenticatedPrincipal | None
) -> bool:
    """Delete the workspace's own key for a provider; the platform key, if offered, becomes the default.

    ``audit_principal`` records ``integration.credentials.delete`` in the same transaction; it is ``None`` only for a
    caller that audits the change itself. Callers commit.
    """
    _key_fields(provider_id)
    deleted = await delete_stored_workspace_connection(session, provider_id=provider_id)
    if deleted is not None and audit_principal is not None:
        await _audit_key_change(
            session,
            audit_principal=audit_principal,
            provider_id=provider_id,
            action="integration.credentials.delete",
            before=_audit_state(deleted),
            after={"configured": False, "deleted": True},
        )
    return deleted is not None


def _unusable_reason(record: ConnectionRecord) -> tuple[ApiKeyUnavailableReason, str] | None:
    if record.status == "disabled":
        return "disabled", "is turned off for this workspace"
    if record.status != "active":
        return "needs_reentry", "must be entered again in Integrations settings"
    if record.shared_with is not None:
        return "restricted", "is restricted to particular agents"
    return None


def _platform_value_missing(record: ConnectionRecord) -> bool:
    if record.credential_source != "platform":
        return False
    return platform_key_fields(api_key_manifest(record.provider_id)) is None


def _display_name(provider_id: str) -> str:
    manifest = INTEGRATION_MANIFESTS.get(provider_id)
    return manifest.display_name if manifest is not None else provider_id


def workspace_api_key(record: ConnectionRecord | None, *, provider_id: str) -> WorkspaceApiKey:
    """The usable key a provider's default connection holds or refers to, or ``WorkspaceApiKeyUnavailable``."""
    display_name = _display_name(provider_id)
    if record is None:
        raise WorkspaceApiKeyUnavailable(
            provider_id, "not_configured", f"No {display_name} key is configured for this workspace."
        )
    unusable = _unusable_reason(record)
    if unusable is not None:
        reason, phrase = unusable
        raise WorkspaceApiKeyUnavailable(provider_id, reason, f"This workspace's {display_name} key {phrase}.")
    if record.credential_source == "platform":
        fields = platform_key_fields(api_key_manifest(provider_id))
        if fields is None:
            raise WorkspaceApiKeyUnavailable(
                provider_id,
                "platform_key_missing",
                f"This deployment no longer supplies a {display_name} key.",
            )
        return WorkspaceApiKey(provider_id=provider_id, connection_id=record.id, source="platform", fields=fields)
    try:
        stored = _secret_fields(record)
    except (ConnectionSecretDecryptionError, ValueError) as exc:
        logger.error(
            "A stored workspace key could not be opened",
            event="connections.workspace_key_unreadable",
            data={"provider_id": provider_id, "connection_id": record.id, "error_type": type(exc).__name__},
        )
        raise WorkspaceApiKeyUnavailable(
            provider_id,
            "needs_reentry",
            f"This workspace's {display_name} key cannot be read and must be entered again.",
        ) from exc
    _allowed, required = _key_fields(provider_id)
    if not required <= set(stored):
        raise WorkspaceApiKeyUnavailable(
            provider_id, "needs_reentry", f"This workspace's {display_name} key must be entered again."
        )
    if not provider_id.startswith("custom_api:"):
        for spec_field in api_key_manifest(provider_id).fields:
            if spec_field.field_id not in stored and spec_field.default is not None:
                stored[spec_field.field_id] = spec_field.default
    return WorkspaceApiKey(provider_id=provider_id, connection_id=record.id, source="tenant", fields=stored)


async def resolve_workspace_api_keys(
    session: AsyncSession, *, provider_ids: tuple[str, ...]
) -> dict[str, WorkspaceApiKey | WorkspaceApiKeyUnavailable]:
    """Each provider's usable key, or why it has none, from one read of the default connections."""
    for provider_id in provider_ids:
        _key_fields(provider_id)
    defaults = await default_workspace_connections(session, provider_ids=provider_ids)
    resolved: dict[str, WorkspaceApiKey | WorkspaceApiKeyUnavailable] = {}
    for provider_id in provider_ids:
        try:
            resolved[provider_id] = workspace_api_key(defaults.get(provider_id), provider_id=provider_id)
        except WorkspaceApiKeyUnavailable as exc:
            resolved[provider_id] = exc
    return resolved


async def resolve_workspace_api_key(session: AsyncSession, *, provider_id: str) -> WorkspaceApiKey:
    """The provider's usable key, or ``WorkspaceApiKeyUnavailable``."""
    result = (await resolve_workspace_api_keys(session, provider_ids=(provider_id,)))[provider_id]
    if isinstance(result, WorkspaceApiKeyUnavailable):
        raise result
    return result


async def resolve_tenant_workspace_api_key(
    tenant_id: str, *, provider_id: str, session: AsyncSession | None = None
) -> WorkspaceApiKey:
    """The provider's usable key in ``tenant_id``'s workspace, or ``WorkspaceApiKeyUnavailable``.

    Read in the caller's ``session`` (one on ``tenant_id``'s database) or in a session of its own.
    """
    require_matching_tenant_identity(tenant_id)
    async with tenant_context(tenant_id), session_scope(await get_database(), session) as scoped:
        return await resolve_workspace_api_key(scoped, provider_id=provider_id)


async def resolve_external_api_key(provider: str, tenant_id: str | None = None) -> str | None:
    """One field of the current workspace's key, by provider key id (``perplexity``, ``reddit_client_secret``).

    For trusted installation code that sends a key itself. ``None`` when the workspace has no key for the
    provider; a key it has but cannot use (unreadable, incomplete, turned off) raises ``WorkspaceApiKeyUnavailable``.
    """

    tenant = tenant_id or get_tenant_id() or resolved_tenant_name()
    if not tenant:
        raise ValueError("Resolving a workspace key requires a tenant")
    integration_id, field_id = integration_location_for_key_id(normalize_external_api_key_provider(provider))
    try:
        api_key = await resolve_tenant_workspace_api_key(tenant, provider_id=integration_id)
    except WorkspaceApiKeyUnavailable as exc:
        if exc.reason == "not_configured":
            return None
        raise
    return api_key.fields.get(field_id)


def _usable(record: ConnectionRecord | None) -> bool:
    return record is not None and _unusable_reason(record) is None and not _platform_value_missing(record)


def _stored_status(record: ConnectionRecord | None) -> str:
    if record is None:
        return INTEGRATION_STATUS_UNCONFIGURED
    if record.last_error_code is not None:
        return INTEGRATION_STATUS_ERROR
    if record.last_checked_at is not None:
        return INTEGRATION_STATUS_CONNECTED
    return INTEGRATION_STATUS_CONFIGURED


def _manifest_status(manifest: IntegrationManifest, records: list[ConnectionRecord]) -> IntegrationStatus:
    by_account = {record.external_account_id: record for record in records}
    stored = by_account.get(WORKSPACE_STORED_ACCOUNT)
    platform = by_account.get(WORKSPACE_PLATFORM_ACCOUNT)
    default = next((record for record in records if record.is_default), None)
    hints = stored.secret_hints if stored is not None and stored.secret_hints is not None else {}
    fields = tuple(
        IntegrationFieldStatus(
            field_id=spec_field.field_id,
            key_id=spec_field.key_id,
            display_name=spec_field.display_name,
            description=spec_field.description,
            tenant_configured=spec_field.field_id in hints,
            platform_configured=platform is not None and _platform_field_value(spec_field) is not None,
            last_four=hints.get(spec_field.field_id),
        )
        for spec_field in manifest.fields
    )
    configured = _usable(default)
    source: Literal["tenant", "platform", "none"] = "none"
    if configured and default is not None:
        source = "tenant" if default.credential_source == "stored" else "platform"
    return IntegrationStatus(
        integration_id=manifest.provider_id,
        display_name=manifest.display_name,
        category=manifest.category,
        description=manifest.description,
        configured=configured,
        source=source,
        status=_stored_status(stored),
        is_active=stored is not None and stored.status == "active",
        last_tested_at=stored.last_checked_at if stored is not None else None,
        last_test_error=stored.last_error_message if stored is not None else None,
        fields=fields,
    )


def integration_statuses(records: list[ConnectionRecord]) -> list[IntegrationStatus]:
    """The key state of every registered manifest, given the workspace's API-key connections.

    A manifest that does not use API keys has no fields and no connections here.
    """
    records_by_provider: dict[str, list[ConnectionRecord]] = {}
    for record in records:
        records_by_provider.setdefault(record.provider_id, []).append(record)
    return [
        _manifest_status(INTEGRATION_MANIFESTS[provider_id], records_by_provider.get(provider_id, []))
        for provider_id in sorted(INTEGRATION_MANIFESTS)
    ]


async def list_integration_statuses(session: AsyncSession) -> list[IntegrationStatus]:
    """The key state of every registered manifest, from one read of the workspace's API-key connections."""
    api_key_ids = tuple(manifest.provider_id for manifest in api_key_manifests())
    return integration_statuses(await workspace_connections(session, provider_ids=api_key_ids))


@dataclass(frozen=True, slots=True)
class StoredKeyState:
    """A custom API's stored key: whether it is usable, its hint, and its latest connection test."""

    configured: bool
    last_four: str | None
    status: str
    last_tested_at: datetime | None
    last_test_error: str | None


async def stored_key_states(session: AsyncSession, *, provider_ids: tuple[str, ...]) -> dict[str, StoredKeyState]:
    """The stored key of each named provider, in one query; providers without one are absent."""
    states: dict[str, StoredKeyState] = {}
    for record in await workspace_connections(session, provider_ids=provider_ids):
        if record.external_account_id != WORKSPACE_STORED_ACCOUNT:
            continue
        hints = record.secret_hints or {}
        states[record.provider_id] = StoredKeyState(
            configured=_usable(record) and CUSTOM_API_KEY_FIELD in hints,
            last_four=hints.get(CUSTOM_API_KEY_FIELD),
            status=_stored_status(record),
            last_tested_at=record.last_checked_at,
            last_test_error=record.last_error_message,
        )
    return states


async def record_stored_key_check(session: AsyncSession, *, provider_id: str, error: str | None) -> bool:
    """Record a connection test of the workspace's own stored key; ``False`` when the workspace stores none."""
    stored = await stored_workspace_connection(session, provider_id=provider_id, lock=True)
    if stored is None:
        return False
    return await record_workspace_connection_check(
        session,
        connection_id=stored.id,
        error_code=PROBE_FAILED_ERROR_CODE if error is not None else None,
        error_message=error,
        checked_at=utc_now_aware(),
        status=stored.status,
    )


async def converge_platform_api_keys(session: AsyncSession) -> tuple[list[str], list[str]]:
    """Offer each API-key provider's platform key to the workspace exactly while the deployment configures it."""
    offered: list[str] = []
    withdrawn: list[str] = []
    for manifest in api_key_manifests():
        (offered if platform_key_fields(manifest) is not None else withdrawn).append(manifest.provider_id)
    return await converge_platform_connections(
        session, offered=tuple(offered), withdrawn=tuple(withdrawn), created_by=PLATFORM_KEY_CREATOR
    )


__all__ = [
    "CUSTOM_API_KEY_FIELD",
    "INTEGRATION_STATUS_CONFIGURED",
    "INTEGRATION_STATUS_CONNECTED",
    "INTEGRATION_STATUS_ERROR",
    "INTEGRATION_STATUS_UNCONFIGURED",
    "PLATFORM_KEY_CREATOR",
    "IntegrationFieldStatus",
    "IntegrationStatus",
    "StoredKeyState",
    "WorkspaceApiKey",
    "WorkspaceApiKeyUnavailable",
    "api_key_manifest",
    "api_key_manifests",
    "converge_platform_api_keys",
    "delete_workspace_api_key",
    "integration_statuses",
    "list_integration_statuses",
    "platform_key_fields",
    "record_stored_key_check",
    "resolve_external_api_key",
    "resolve_tenant_workspace_api_key",
    "resolve_workspace_api_key",
    "resolve_workspace_api_keys",
    "save_workspace_api_key",
    "stored_key_states",
    "workspace_api_key",
]
