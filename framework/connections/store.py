"""Tenant-database storage for connected provider accounts.

A row is one account on one provider, owned by a member (``owner_kind='user'``) or shared by the workspace. A
member may connect several accounts of one provider; exactly one per owner and provider is the default a tool
uses. The token material is AES-256-GCM ciphertext bound to the tenant, the row id, the provider and the owner,
so a ciphertext moved to any other row fails to decrypt. Every read is bounded by an exact key or an explicit
limit.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import json
from typing import Any, Literal, cast
import uuid

import sqlalchemy as sa
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from framework.connections.key_provider import ConnectionSecretContext, EncryptedSecret, get_key_provider
from framework.database.connection import get_current_tenant
from framework.database.migration_models import ConnectionModel
from framework.utils.datetime_utils import utc_now_aware

ConnectionOwnerKind = Literal["user", "workspace"]
ConnectionStatus = Literal["active", "needs_reauth", "revoked", "disabled"]
ConnectionCredentialSource = Literal["stored", "platform"]
WorkspaceSecretAuthMethod = Literal["api_key", "personal_access_token"]

MAX_CONNECTIONS_PAGE = 200
MAX_WORKSPACE_PROVIDERS = 1000


class ConnectionStoreError(RuntimeError):
    """A connection write could not be applied as requested."""


@dataclass(frozen=True, slots=True)
class OAuthTokenSecret:
    """The secret part of an OAuth connection. Never logged, serialized to clients, or stored in plaintext."""

    access_token: str = field(repr=False)
    refresh_token: str | None = field(repr=False)
    token_type: str

    def __post_init__(self) -> None:
        if not isinstance(self.access_token, str) or not self.access_token:
            raise ValueError("OAuth access_token must be a non-empty string")
        if self.refresh_token is not None and (not isinstance(self.refresh_token, str) or not self.refresh_token):
            raise ValueError("OAuth refresh_token must be a non-empty string when present")
        if self.token_type.lower() != "bearer":
            raise ValueError(f"Unsupported OAuth token_type {self.token_type!r}; only Bearer tokens are supported")

    def to_bytes(self) -> bytes:
        return json.dumps(
            {"access_token": self.access_token, "refresh_token": self.refresh_token, "token_type": "Bearer"},
            separators=(",", ":"),
        ).encode("utf-8")

    @classmethod
    def from_bytes(cls, raw: bytes) -> OAuthTokenSecret:
        payload = json.loads(raw)
        if not isinstance(payload, dict) or set(payload) != {"access_token", "refresh_token", "token_type"}:
            raise ValueError("Stored OAuth connection secret is malformed")
        return cls(
            access_token=payload["access_token"],
            refresh_token=payload["refresh_token"],
            token_type=payload["token_type"],
        )


@dataclass(frozen=True, slots=True)
class ConnectionRecord:
    """A stored connection. ``secret_ciphertext`` stays encrypted; ``decrypt_connection_secret`` opens it.

    A ``platform`` credential source is a workspace API-key connection that refers to the deployment's own key for
    the provider; it holds no ciphertext. ``secret_hints`` are non-secret last-four hints per credential field.
    ``shared_with`` is null for a workspace connection every agent may use.
    """

    id: str
    provider_id: str
    auth_method: str
    owner_kind: ConnectionOwnerKind
    owner_user_id: str | None
    external_account_id: str
    label: str
    is_default: bool
    granted_capabilities: tuple[str, ...]
    granted_scopes: tuple[str, ...]
    status: ConnectionStatus
    secret_version: int
    offline: bool
    token_expires_at: datetime | None
    issuer: str | None
    last_error_code: str | None
    created_by: str
    created_at: datetime
    updated_at: datetime
    key_id: str | None
    credential_source: ConnectionCredentialSource
    secret_hints: dict[str, str] | None
    shared_with: tuple[str, ...] | None
    last_checked_at: datetime | None
    last_error_message: str | None
    secret_ciphertext: str | None = field(repr=False)


def _record(row: Any) -> ConnectionRecord:
    return ConnectionRecord(
        id=str(row.id),
        provider_id=row.provider_id,
        auth_method=row.auth_method,
        owner_kind=row.owner_kind,
        owner_user_id=row.owner_user_id,
        external_account_id=row.external_account_id,
        label=row.label,
        is_default=row.is_default,
        granted_capabilities=tuple(row.granted_capabilities),
        granted_scopes=tuple(row.granted_scopes),
        status=row.status,
        secret_version=row.secret_version,
        offline=row.offline,
        token_expires_at=row.token_expires_at,
        issuer=row.issuer,
        last_error_code=row.last_error_code,
        created_by=row.created_by,
        created_at=row.created_at,
        updated_at=row.updated_at,
        key_id=row.key_id,
        credential_source=row.credential_source,
        secret_hints=dict(row.secret_hints) if row.secret_hints is not None else None,
        shared_with=tuple(row.shared_with) if row.shared_with is not None else None,
        last_checked_at=row.last_checked_at,
        last_error_message=row.last_error_message,
        secret_ciphertext=row.secret_ciphertext,
    )


def _current_tenant() -> str:
    tenant = get_current_tenant()
    if not tenant:
        raise ConnectionStoreError("Connection secrets require a tenant context")
    return tenant


def _secret_context(
    *, connection_id: str, provider_id: str, owner_kind: str, owner_user_id: str | None
) -> ConnectionSecretContext:
    return ConnectionSecretContext(
        tenant=_current_tenant(),
        connection_id=connection_id,
        provider_id=provider_id,
        owner_kind=owner_kind,
        owner_user_id=owner_user_id,
    )


def _encrypt(secret: OAuthTokenSecret, context: ConnectionSecretContext) -> EncryptedSecret:
    return _seal(secret.to_bytes(), context)


def _seal(plaintext: bytes, context: ConnectionSecretContext) -> EncryptedSecret:
    return get_key_provider().encrypt(plaintext, associated_data=context.associated_data())


def open_connection_secret(record: ConnectionRecord) -> bytes:
    """A stored connection's secret bytes; raises ``ConnectionSecretDecryptionError`` if its binding is wrong."""
    if record.credential_source != "stored" or record.secret_ciphertext is None or record.key_id is None:
        raise ConnectionStoreError(f"Connection {record.id} refers to a platform credential and stores no secret")
    context = _secret_context(
        connection_id=record.id,
        provider_id=record.provider_id,
        owner_kind=record.owner_kind,
        owner_user_id=record.owner_user_id,
    )
    return get_key_provider().decrypt(
        EncryptedSecret(key_id=record.key_id, ciphertext=record.secret_ciphertext),
        associated_data=context.associated_data(),
    )


def decrypt_connection_secret(record: ConnectionRecord) -> OAuthTokenSecret:
    """Open an OAuth connection's token material; raises ``ConnectionSecretDecryptionError`` if its binding is wrong."""
    return OAuthTokenSecret.from_bytes(open_connection_secret(record))


def _require_user_id(owner_user_id: str) -> str:
    if not isinstance(owner_user_id, str) or not owner_user_id or owner_user_id != owner_user_id.strip():
        raise ValueError("owner_user_id must be a non-empty exact string")
    return owner_user_id


async def save_user_oauth_connection(
    session: AsyncSession,
    *,
    provider_id: str,
    owner_user_id: str,
    external_account_id: str,
    label: str,
    granted_capabilities: tuple[str, ...],
    granted_scopes: tuple[str, ...],
    secret: OAuthTokenSecret,
    token_expires_at: datetime | None,
    issuer: str,
    retainable_capabilities: frozenset[str] = frozenset(),
) -> ConnectionRecord:
    """Store a member's OAuth grant for one provider account.

    Reconnecting an account already stored for this member replaces its secret and grants in place, and keeps
    the capabilities it already held that are in ``retainable_capabilities`` (those the new grant's scopes still
    cover); a new account is added with exactly ``granted_capabilities``, and becomes the default when the member
    has no default for the provider. Callers commit.
    """
    _require_user_id(owner_user_id)
    if not external_account_id or not label:
        raise ValueError("A connection requires an external account id and a label")
    await session.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtext(:identity))"),
        {"identity": f"connections:user:{owner_user_id}:{provider_id}"},
    )
    existing = (
        await session.execute(
            sa.select(ConnectionModel)
            .where(
                ConnectionModel.owner_kind == "user",
                ConnectionModel.owner_user_id == owner_user_id,
                ConnectionModel.provider_id == provider_id,
                ConnectionModel.external_account_id == external_account_id,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    now = utc_now_aware()
    if existing is not None:
        retained = [name for name in _record(existing).granted_capabilities if name in retainable_capabilities]
        granted_capabilities = tuple(dict.fromkeys((*granted_capabilities, *retained)))
        context = _secret_context(
            connection_id=str(existing.id), provider_id=provider_id, owner_kind="user", owner_user_id=owner_user_id
        )
        encrypted = _encrypt(secret, context)
        row = (
            await session.execute(
                sa.update(ConnectionModel)
                .where(ConnectionModel.id == existing.id)
                .values(
                    label=label,
                    granted_capabilities=list(granted_capabilities),
                    granted_scopes=list(granted_scopes),
                    secret_ciphertext=encrypted.ciphertext,
                    key_id=encrypted.key_id,
                    secret_version=ConnectionModel.secret_version + 1,
                    offline=secret.refresh_token is not None,
                    token_expires_at=token_expires_at,
                    issuer=issuer,
                    status="active",
                    last_error_code=None,
                    last_checked_at=now,
                    updated_at=now,
                )
                .returning(ConnectionModel)
            )
        ).scalar_one()
        return _record(row)

    has_default = (
        await session.execute(
            sa.select(ConnectionModel.id).where(
                ConnectionModel.owner_kind == "user",
                ConnectionModel.owner_user_id == owner_user_id,
                ConnectionModel.provider_id == provider_id,
                ConnectionModel.is_default.is_(True),
            )
        )
    ).scalar_one_or_none() is not None
    connection_id = str(uuid.uuid4())
    context = _secret_context(
        connection_id=connection_id, provider_id=provider_id, owner_kind="user", owner_user_id=owner_user_id
    )
    encrypted = _encrypt(secret, context)
    row = (
        await session.execute(
            sa.insert(ConnectionModel)
            .values(
                id=uuid.UUID(connection_id),
                provider_id=provider_id,
                auth_method="oauth2_authorization_code",
                owner_kind="user",
                owner_user_id=owner_user_id,
                external_account_id=external_account_id,
                label=label,
                is_default=not has_default,
                granted_capabilities=list(granted_capabilities),
                granted_scopes=list(granted_scopes),
                secret_ciphertext=encrypted.ciphertext,
                key_id=encrypted.key_id,
                secret_version=1,
                offline=secret.refresh_token is not None,
                token_expires_at=token_expires_at,
                issuer=issuer,
                status="active",
                last_checked_at=now,
                created_by=owner_user_id,
                created_at=now,
                updated_at=now,
            )
            .returning(ConnectionModel)
        )
    ).scalar_one()
    return _record(row)


async def list_user_connections(session: AsyncSession, *, owner_user_id: str, limit: int) -> list[ConnectionRecord]:
    """A member's connections, ordered by provider then age, at most ``limit`` rows."""
    _require_user_id(owner_user_id)
    if type(limit) is not int or not 1 <= limit <= MAX_CONNECTIONS_PAGE:
        raise ValueError(f"limit must be an integer between 1 and {MAX_CONNECTIONS_PAGE}")
    rows = (
        (
            await session.execute(
                sa.select(ConnectionModel)
                .where(ConnectionModel.owner_kind == "user", ConnectionModel.owner_user_id == owner_user_id)
                .order_by(ConnectionModel.provider_id, ConnectionModel.created_at, ConnectionModel.id)
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    return [_record(row) for row in rows]


async def list_user_connections_needing_attention(
    session: AsyncSession, *, owner_user_id: str, limit: int
) -> list[ConnectionRecord]:
    """A member's connections that must be reconnected (``needs_reauth``), most recently flagged first."""
    _require_user_id(owner_user_id)
    if type(limit) is not int or not 1 <= limit <= MAX_CONNECTIONS_PAGE:
        raise ValueError(f"limit must be an integer between 1 and {MAX_CONNECTIONS_PAGE}")
    rows = (
        (
            await session.execute(
                sa.select(ConnectionModel)
                .where(
                    ConnectionModel.owner_kind == "user",
                    ConnectionModel.owner_user_id == owner_user_id,
                    ConnectionModel.status == "needs_reauth",
                )
                .order_by(ConnectionModel.updated_at.desc(), ConnectionModel.id)
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    return [_record(row) for row in rows]


async def held_user_capabilities(session: AsyncSession, *, owner_user_id: str, provider_id: str) -> frozenset[str]:
    """Every capability the member's accounts of one provider hold, in one query."""
    _require_user_id(owner_user_id)
    rows = await session.execute(
        sa.select(sa.func.jsonb_array_elements_text(ConnectionModel.granted_capabilities)).where(
            ConnectionModel.owner_kind == "user",
            ConnectionModel.owner_user_id == owner_user_id,
            ConnectionModel.provider_id == provider_id,
        )
    )
    return frozenset(rows.scalars())


async def default_user_connections(
    session: AsyncSession, *, owner_user_id: str, provider_ids: tuple[str, ...]
) -> dict[str, ConnectionRecord]:
    """The member's default connection for each named provider, in one query (at most one row per provider)."""
    _require_user_id(owner_user_id)
    if not provider_ids:
        return {}
    rows = (
        (
            await session.execute(
                sa.select(ConnectionModel).where(
                    ConnectionModel.owner_kind == "user",
                    ConnectionModel.owner_user_id == owner_user_id,
                    ConnectionModel.provider_id.in_(provider_ids),
                    ConnectionModel.is_default.is_(True),
                )
            )
        )
        .scalars()
        .all()
    )
    records = [_record(row) for row in rows]
    return {record.provider_id: record for record in records}


async def get_connection(session: AsyncSession, *, connection_id: str) -> ConnectionRecord | None:
    row = await session.get(ConnectionModel, uuid.UUID(connection_id))
    return _record(row) if row is not None else None


async def replace_connection_secret(
    session: AsyncSession,
    *,
    record: ConnectionRecord,
    expected_secret_version: int,
    secret: OAuthTokenSecret,
    token_expires_at: datetime | None,
    granted_scopes: tuple[str, ...],
) -> ConnectionRecord | None:
    """Write a refreshed secret only if no other writer changed the row since ``expected_secret_version``."""
    context = _secret_context(
        connection_id=record.id,
        provider_id=record.provider_id,
        owner_kind=record.owner_kind,
        owner_user_id=record.owner_user_id,
    )
    encrypted = _encrypt(secret, context)
    now = utc_now_aware()
    row = (
        await session.execute(
            sa.update(ConnectionModel)
            .where(
                ConnectionModel.id == uuid.UUID(record.id),
                ConnectionModel.secret_version == expected_secret_version,
                ConnectionModel.status == "active",
            )
            .values(
                secret_ciphertext=encrypted.ciphertext,
                key_id=encrypted.key_id,
                secret_version=expected_secret_version + 1,
                offline=secret.refresh_token is not None,
                token_expires_at=token_expires_at,
                granted_scopes=list(granted_scopes),
                last_error_code=None,
                last_checked_at=now,
                updated_at=now,
            )
            .returning(ConnectionModel)
        )
    ).scalar_one_or_none()
    return _record(row) if row is not None else None


async def mark_connection_needs_reauth(
    session: AsyncSession, *, connection_id: str, expected_secret_version: int, error_code: str
) -> bool:
    """Flip a connection to ``needs_reauth`` unless another writer replaced its secret meanwhile."""
    now = utc_now_aware()
    result = await session.execute(
        sa.update(ConnectionModel)
        .where(
            ConnectionModel.id == uuid.UUID(connection_id),
            ConnectionModel.secret_version == expected_secret_version,
        )
        .values(status="needs_reauth", last_error_code=error_code, last_checked_at=now, updated_at=now)
    )
    return result.rowcount == 1


async def delete_user_connection(
    session: AsyncSession, *, owner_user_id: str, connection_id: str
) -> ConnectionRecord | None:
    """Delete one of a member's connections, ciphertext included, and promote their newest remaining account
    of the same provider to default when the deleted one was the default. Callers commit."""
    _require_user_id(owner_user_id)
    row = (
        await session.execute(
            sa.delete(ConnectionModel)
            .where(
                ConnectionModel.id == uuid.UUID(connection_id),
                ConnectionModel.owner_kind == "user",
                ConnectionModel.owner_user_id == owner_user_id,
            )
            .returning(ConnectionModel)
        )
    ).scalar_one_or_none()
    if row is None:
        return None
    deleted = _record(row)
    if deleted.is_default:
        replacement = (
            sa.select(ConnectionModel.id)
            .where(
                ConnectionModel.owner_kind == "user",
                ConnectionModel.owner_user_id == owner_user_id,
                ConnectionModel.provider_id == deleted.provider_id,
            )
            .order_by(ConnectionModel.created_at.desc(), ConnectionModel.id)
            .limit(1)
            .scalar_subquery()
        )
        await session.execute(
            sa.update(ConnectionModel)
            .where(ConnectionModel.id == replacement)
            .values(is_default=True, updated_at=utc_now_aware())
        )
    return deleted


WORKSPACE_STORED_ACCOUNT = "workspace"
"""``external_account_id`` of a workspace's own stored secret for a provider (an API key or a configuration token)."""
WORKSPACE_PLATFORM_ACCOUNT = "platform"
"""``external_account_id`` of the reference to the deployment's own key for a provider."""


async def _lock_workspace_provider(session: AsyncSession, provider_id: str) -> None:
    await session.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtext(:identity))"),
        {"identity": f"connections:workspace:{provider_id}"},
    )


def _require_provider_ids(provider_ids: tuple[str, ...]) -> None:
    if not isinstance(provider_ids, tuple) or len(provider_ids) > MAX_WORKSPACE_PROVIDERS:
        raise ValueError(f"provider_ids must be a tuple of at most {MAX_WORKSPACE_PROVIDERS} provider ids")


async def workspace_connections(session: AsyncSession, *, provider_ids: tuple[str, ...]) -> list[ConnectionRecord]:
    """Every workspace connection of the named providers, in one query, ordered by provider then account."""
    _require_provider_ids(provider_ids)
    if not provider_ids:
        return []
    rows = (
        (
            await session.execute(
                sa.select(ConnectionModel)
                .where(ConnectionModel.owner_kind == "workspace", ConnectionModel.provider_id.in_(provider_ids))
                .order_by(ConnectionModel.provider_id, ConnectionModel.external_account_id)
            )
        )
        .scalars()
        .all()
    )
    return [_record(row) for row in rows]


async def default_workspace_connections(
    session: AsyncSession, *, provider_ids: tuple[str, ...]
) -> dict[str, ConnectionRecord]:
    """The workspace's default connection for each named provider, in one query (at most one row per provider)."""
    _require_provider_ids(provider_ids)
    if not provider_ids:
        return {}
    rows = (
        (
            await session.execute(
                sa.select(ConnectionModel).where(
                    ConnectionModel.owner_kind == "workspace",
                    ConnectionModel.provider_id.in_(provider_ids),
                    ConnectionModel.is_default.is_(True),
                )
            )
        )
        .scalars()
        .all()
    )
    return {record.provider_id: record for record in (_record(row) for row in rows)}


async def stored_workspace_connection(
    session: AsyncSession, *, provider_id: str, lock: bool = False
) -> ConnectionRecord | None:
    """The workspace's own stored secret for a provider; ``lock`` serializes writers of that provider."""
    if lock:
        await _lock_workspace_provider(session, provider_id)
    query = sa.select(ConnectionModel).where(
        ConnectionModel.owner_kind == "workspace",
        ConnectionModel.provider_id == provider_id,
        ConnectionModel.external_account_id == WORKSPACE_STORED_ACCOUNT,
    )
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    row = (await session.execute(query)).scalar_one_or_none()
    return _record(row) if row is not None else None


async def _set_workspace_default(session: AsyncSession, *, provider_id: str, connection_id: uuid.UUID) -> None:
    now = utc_now_aware()
    await session.execute(
        sa.update(ConnectionModel)
        .where(
            ConnectionModel.owner_kind == "workspace",
            ConnectionModel.provider_id == provider_id,
            ConnectionModel.is_default.is_(True),
            ConnectionModel.id != connection_id,
        )
        .values(is_default=False, updated_at=now)
    )
    await session.execute(
        sa.update(ConnectionModel).where(ConnectionModel.id == connection_id).values(is_default=True, updated_at=now)
    )


async def save_workspace_secret(
    session: AsyncSession,
    *,
    provider_id: str,
    auth_method: WorkspaceSecretAuthMethod,
    label: str,
    secret: bytes,
    secret_hints: dict[str, str] | None,
    saved_by: str,
) -> ConnectionRecord:
    """Store or replace the workspace's own secret for a provider and make it the provider's default.

    The secret is sealed to its row; replacing it bumps ``secret_version`` and clears any recorded check result.
    Callers commit.
    """
    _require_user_id(saved_by)
    if not label:
        raise ValueError("A workspace connection requires a label")
    existing = await stored_workspace_connection(session, provider_id=provider_id, lock=True)
    now = utc_now_aware()
    connection_id = existing.id if existing is not None else str(uuid.uuid4())
    context = _secret_context(
        connection_id=connection_id, provider_id=provider_id, owner_kind="workspace", owner_user_id=None
    )
    sealed = _seal(secret, context)
    hints = secret_hints if secret_hints is not None else sa.null()
    if existing is not None:
        if existing.auth_method != auth_method:
            raise ConnectionStoreError(
                f"Workspace connection to {provider_id!r} uses {existing.auth_method}, not {auth_method}"
            )
        await session.execute(
            sa.update(ConnectionModel)
            .where(ConnectionModel.id == uuid.UUID(connection_id))
            .values(
                label=label,
                secret_ciphertext=sealed.ciphertext,
                key_id=sealed.key_id,
                secret_hints=hints,
                secret_version=ConnectionModel.secret_version + 1,
                status="active",
                last_error_code=None,
                last_error_message=None,
                last_checked_at=None,
                updated_at=now,
            )
        )
    else:
        await session.execute(
            sa.insert(ConnectionModel).values(
                id=uuid.UUID(connection_id),
                provider_id=provider_id,
                auth_method=auth_method,
                owner_kind="workspace",
                owner_user_id=None,
                external_account_id=WORKSPACE_STORED_ACCOUNT,
                label=label,
                is_default=False,
                granted_capabilities=[],
                granted_scopes=[],
                shared_with=sa.null(),
                credential_source="stored",
                secret_ciphertext=sealed.ciphertext,
                key_id=sealed.key_id,
                secret_hints=hints,
                secret_version=1,
                offline=False,
                status="active",
                created_by=saved_by,
                created_at=now,
                updated_at=now,
            )
        )
    await _set_workspace_default(session, provider_id=provider_id, connection_id=uuid.UUID(connection_id))
    saved = await get_connection(session, connection_id=connection_id)
    if saved is None:
        raise ConnectionStoreError(f"Workspace connection to {provider_id!r} was not saved")
    return saved


async def delete_stored_workspace_connection(session: AsyncSession, *, provider_id: str) -> ConnectionRecord | None:
    """Delete the workspace's own secret for a provider, ciphertext included; the platform key, if the deployment
    offers one, becomes the default. Callers commit."""
    existing = await stored_workspace_connection(session, provider_id=provider_id, lock=True)
    if existing is None:
        return None
    await session.execute(sa.delete(ConnectionModel).where(ConnectionModel.id == uuid.UUID(existing.id)))
    if existing.is_default:
        await session.execute(
            sa.update(ConnectionModel)
            .where(
                ConnectionModel.owner_kind == "workspace",
                ConnectionModel.provider_id == provider_id,
                ConnectionModel.external_account_id == WORKSPACE_PLATFORM_ACCOUNT,
            )
            .values(is_default=True, updated_at=utc_now_aware())
        )
    return existing


async def converge_platform_connections(
    session: AsyncSession, *, offered: tuple[str, ...], withdrawn: tuple[str, ...], created_by: str
) -> tuple[list[str], list[str]]:
    """Add a platform-key connection for every ``offered`` provider that has none, and delete those of
    ``withdrawn`` providers. A new platform connection is the default only when the provider has no default; a
    platform connection an admin disabled stays as it is whether its provider is offered or withdrawn. Returns the
    provider ids added and removed. Callers commit.
    """
    _require_provider_ids(offered)
    _require_provider_ids(withdrawn)
    if set(offered) & set(withdrawn):
        raise ValueError("A provider cannot be both offered and withdrawn")
    added: list[str] = []
    removed: list[str] = []
    now = utc_now_aware()
    for provider_id in offered:
        await _lock_workspace_provider(session, provider_id)
        inserted = (
            await session.execute(
                sa.text(
                    """
                    INSERT INTO connections (
                        id, provider_id, auth_method, owner_kind, owner_user_id, external_account_id, label,
                        is_default, granted_capabilities, granted_scopes, shared_with, credential_source,
                        secret_ciphertext, key_id, secret_hints, secret_version, offline, status, created_by,
                        created_at, updated_at
                    )
                    SELECT
                        CAST(:id AS uuid), CAST(:provider_id AS VARCHAR), 'api_key', 'workspace', NULL, :account,
                        'Platform key',
                        NOT EXISTS (
                            SELECT 1 FROM connections
                            WHERE owner_kind = 'workspace' AND is_default
                              AND provider_id = CAST(:provider_id AS VARCHAR)
                        ),
                        '[]'::jsonb, '[]'::jsonb, NULL, 'platform', NULL, NULL, NULL, 1, false, 'active',
                        :created_by, :now, :now
                    ON CONFLICT (provider_id, external_account_id) WHERE owner_kind = 'workspace' DO NOTHING
                    RETURNING provider_id
                    """
                ),
                {
                    "id": str(uuid.uuid4()),
                    "provider_id": provider_id,
                    "account": WORKSPACE_PLATFORM_ACCOUNT,
                    "created_by": created_by,
                    "now": now,
                },
            )
        ).scalar_one_or_none()
        if inserted is not None:
            added.append(provider_id)
    if withdrawn:
        rows = await session.execute(
            sa.delete(ConnectionModel)
            .where(
                ConnectionModel.owner_kind == "workspace",
                ConnectionModel.provider_id.in_(withdrawn),
                ConnectionModel.credential_source == "platform",
                ConnectionModel.status != "disabled",
            )
            .returning(ConnectionModel.provider_id)
        )
        removed.extend(rows.scalars())
    return added, removed


async def record_workspace_connection_check(
    session: AsyncSession,
    *,
    connection_id: str,
    error_code: str | None,
    error_message: str | None,
    checked_at: datetime,
    status: ConnectionStatus = "active",
) -> bool:
    """Record a workspace connection's latest check (a connection test, or a stage of a credential rotation)."""
    if error_message is not None and error_code is None:
        raise ValueError("A check error message requires an error code")
    result = await session.execute(
        sa.update(ConnectionModel)
        .where(ConnectionModel.id == uuid.UUID(connection_id), ConnectionModel.owner_kind == "workspace")
        .values(
            status=status,
            last_error_code=error_code,
            last_error_message=error_message,
            last_checked_at=checked_at,
            updated_at=utc_now_aware(),
        )
    )
    return cast(CursorResult[Any], result).rowcount == 1


__all__ = [
    "MAX_CONNECTIONS_PAGE",
    "MAX_WORKSPACE_PROVIDERS",
    "WORKSPACE_PLATFORM_ACCOUNT",
    "WORKSPACE_STORED_ACCOUNT",
    "ConnectionCredentialSource",
    "ConnectionOwnerKind",
    "ConnectionRecord",
    "ConnectionStatus",
    "ConnectionStoreError",
    "OAuthTokenSecret",
    "WorkspaceSecretAuthMethod",
    "converge_platform_connections",
    "decrypt_connection_secret",
    "default_user_connections",
    "default_workspace_connections",
    "delete_stored_workspace_connection",
    "delete_user_connection",
    "get_connection",
    "held_user_capabilities",
    "list_user_connections",
    "list_user_connections_needing_attention",
    "mark_connection_needs_reauth",
    "open_connection_secret",
    "record_workspace_connection_check",
    "replace_connection_secret",
    "save_user_oauth_connection",
    "save_workspace_secret",
    "stored_workspace_connection",
    "workspace_connections",
]
