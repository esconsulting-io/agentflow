"""Persistence for OAuth grants issued for agent MCP servers (tenant ``agent_mcp_grants`` table).

A grant is one user's consent for one client to use one exposed agent URL. It starts with a single-use authorization
code and, once that code is redeemed, holds a rotating refresh token. Every function here runs against the tenant
database the caller has already bound with ``set_current_tenant``. Reads and single-statement writes join a caller's
session when given one (QRY-1). Code redemption and refresh rotation own their transaction, because a revocation must
commit before they raise. Upstream refresh primitives share the caller's transaction so its row lock covers the
external token rotation.

A redeemed code keeps its hash (with ``code_challenge`` cleared) so a replay is recognised and revokes the grant
(RFC 6749 §4.1.2). A rotated refresh token is kept as ``previous_refresh_token_hash`` so presenting it again revokes
the grant (OAuth 2.1 refresh-token rotation).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
import json
from typing import Any
import uuid

from sqlalchemy import text as sa_text
from sqlalchemy.ext.asyncio import AsyncSession

from framework.agent_mcp.exposure_service import AgentMcpExposure, _row_to_exposure
from framework.agent_mcp.tokens import pkce_s256_matches
from framework.database.connection import tenant_session_scope, tenant_write_scope
from framework.database.legacy_offset import legacy_offset_sql
from framework.observability.enhanced_logger import get_logger

logger = get_logger()

_GRANT_COLUMNS = (
    "id",
    "agent_id",
    "public_id",
    "user_id",
    "user_email",
    "user_name",
    "user_permissions",
    "client_id",
    "client_name",
    "redirect_uri",
    "scope",
    "refresh_expires_at",
    "created_at",
    "last_used_at",
    "revoked_at",
)
_GRANT_SELECT = ", ".join(f"g.{column} AS g_{column}" for column in _GRANT_COLUMNS)


@dataclass(frozen=True, slots=True)
class AgentMcpGrant:
    id: str
    agent_id: str
    public_id: str
    user_id: str
    user_email: str | None
    user_name: str | None
    user_permissions: tuple[str, ...]
    client_id: str
    client_name: str | None
    redirect_uri: str
    scope: str
    refresh_expires_at: datetime | None
    created_at: datetime
    last_used_at: datetime
    revoked_at: datetime | None


class GrantRejected(Exception):
    """A code or refresh token cannot be exchanged. ``reason`` is for logs; clients only see ``invalid_grant``."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class GrantAuthorizationError(Exception):
    """Fresh upstream authority could not be established; retryable failures preserve the client credential."""

    def __init__(self, description: str, *, retryable: bool) -> None:
        super().__init__(description)
        self.description = description
        self.retryable = retryable


GrantAuthorizer = Callable[[AgentMcpGrant, AsyncSession], Awaitable[tuple[str, ...]]]


def _row_to_grant(row: Any) -> AgentMcpGrant:
    mapping = row._mapping
    permissions = mapping["g_user_permissions"]
    if not isinstance(permissions, list) or not all(isinstance(item, str) for item in permissions):
        raise ValueError("agent_mcp_grants.user_permissions must be a JSON array of strings")
    return AgentMcpGrant(
        id=mapping["g_id"],
        agent_id=mapping["g_agent_id"],
        public_id=mapping["g_public_id"],
        user_id=mapping["g_user_id"],
        user_email=mapping["g_user_email"],
        user_name=mapping["g_user_name"],
        user_permissions=tuple(permissions),
        client_id=mapping["g_client_id"],
        client_name=mapping["g_client_name"],
        redirect_uri=mapping["g_redirect_uri"],
        scope=mapping["g_scope"],
        refresh_expires_at=mapping["g_refresh_expires_at"],
        created_at=mapping["g_created_at"],
        last_used_at=mapping["g_last_used_at"],
        revoked_at=mapping["g_revoked_at"],
    )


async def get_active_grant_for_exposure(
    *, public_id: str, grant_id: str, session: AsyncSession | None = None
) -> tuple[AgentMcpExposure, AgentMcpGrant] | None:
    """The enabled exposure at ``public_id`` and its unrevoked grant ``grant_id``, in one read-only query."""
    async with tenant_session_scope(session) as scoped:
        result = await scoped.execute(
            sa_text(
                f"SELECT e.*, {_GRANT_SELECT} "  # nosec B608 - column list is a module constant  # noqa: S608  # QRY-5[module-constant]: `_GRANT_SELECT` is the module column list built from the fixed `_GRANT_COLUMNS` tuple
                "FROM agent_mcp_grants g JOIN agent_mcp_exposures e ON e.agent_id = g.agent_id "
                "WHERE g.id = :grant_id AND g.public_id = :public_id AND e.public_id = :public_id "
                "AND e.enabled AND g.revoked_at IS NULL"
            ),
            {"grant_id": grant_id, "public_id": public_id},
        )
        row = result.first()
    if row is None:
        return None
    return _row_to_exposure(row), _row_to_grant(row)


async def get_enabled_exposure_by_public_id(
    public_id: str, *, session: AsyncSession | None = None
) -> AgentMcpExposure | None:
    async with tenant_session_scope(session) as scoped:
        result = await scoped.execute(
            sa_text("SELECT * FROM agent_mcp_exposures WHERE public_id = :public_id AND enabled"),
            {"public_id": public_id},
        )
        row = result.first()
    return _row_to_exposure(row) if row is not None else None


async def create_grant_with_code(
    *,
    public_id: str,
    agent_id: str,
    user_id: str,
    user_email: str | None,
    user_name: str | None,
    user_permissions: tuple[str, ...],
    client_id: str,
    client_name: str | None,
    redirect_uri: str,
    scope: str,
    code_hash: str,
    code_challenge: str,
    code_ttl_seconds: int,
    upstream_refresh_token_encrypted: str | None = None,
    session: AsyncSession | None = None,
) -> str | None:
    """Insert a grant holding a fresh authorization code.

    The insert only happens while ``agent_id`` is still enabled at ``public_id``, so consent cannot outlive a
    disable or re-create that raced it. Returns the grant id, or ``None`` when the exposure no longer matches.
    """
    async with tenant_write_scope(session) as scoped:
        result = await scoped.execute(
            sa_text(
                "INSERT INTO agent_mcp_grants "
                "(id, agent_id, public_id, user_id, user_email, user_name, user_permissions, client_id, client_name, "
                "redirect_uri, scope, code_hash, code_challenge, code_expires_at, upstream_refresh_token_encrypted) "
                "SELECT :id, e.agent_id, e.public_id, :user_id, :user_email, :user_name, "
                "CAST(:user_permissions AS jsonb), :client_id, :client_name, :redirect_uri, :scope, :code_hash, "
                ":code_challenge, now() + make_interval(secs => CAST(:code_ttl_seconds AS integer)), "
                ":upstream_refresh_token_encrypted "
                "FROM agent_mcp_exposures e "
                "WHERE e.agent_id = :agent_id AND e.public_id = :public_id AND e.enabled "
                "RETURNING id"
            ),
            {
                "id": str(uuid.uuid4()),
                "agent_id": agent_id,
                "public_id": public_id,
                "user_id": user_id,
                "user_email": user_email,
                "user_name": user_name,
                "user_permissions": json.dumps(list(user_permissions)),
                "client_id": client_id,
                "client_name": client_name,
                "redirect_uri": redirect_uri,
                "scope": scope,
                "code_hash": code_hash,
                "code_challenge": code_challenge,
                "code_ttl_seconds": code_ttl_seconds,
                "upstream_refresh_token_encrypted": upstream_refresh_token_encrypted,
            },
        )
        row = result.first()
    return str(row._mapping["id"]) if row is not None else None


_LOCK_GRANT_WITH_EXPOSURE = (
    f"SELECT {_GRANT_SELECT}, g.code_challenge AS g_code_challenge, "  # nosec B608 - column list is a module constant  # noqa: S608  # QRY-5[module-constant]: `_GRANT_SELECT` is the module column list built from the fixed `_GRANT_COLUMNS` tuple
    "g.code_expires_at AS g_code_expires_at, g.refresh_token_hash AS g_refresh_token_hash, "
    "e.enabled AS exposure_enabled, e.public_id AS exposure_public_id, now() AS db_now "
    "FROM agent_mcp_grants g JOIN agent_mcp_exposures e ON e.agent_id = g.agent_id "
)


async def redeem_authorization_code(
    *,
    code_hash: str,
    client_id: str,
    redirect_uri: str,
    public_id: str | None,
    code_verifier: str,
    refresh_token_hash: str,
    refresh_ttl_seconds: int,
    authorize: GrantAuthorizer,
) -> AgentMcpGrant:
    """Exchange an authorization code for the grant's first refresh token, in one transaction.

    ``public_id`` is the resource the client named, or ``None`` when it sent none. Known replayed or invalid
    credentials revoke the grant and raise ``GrantRejected``. Fresh authority is required under the same row lock:
    permanent denial revokes the grant; a retryable failure preserves the client's code. Authority failures raise
    ``GrantAuthorizationError`` after upstream credential updates or revocation commit.
    """
    authorization_error: GrantAuthorizationError | None = None
    # Owns its transaction: a revocation must commit before this raises.
    async with tenant_write_scope(None) as session:
        result = await session.execute(
            sa_text(_LOCK_GRANT_WITH_EXPOSURE + "WHERE g.code_hash = :code_hash FOR UPDATE OF g"),
            {"code_hash": code_hash},
        )
        row = result.first()
        if row is None:
            raise GrantRejected("unknown authorization code")
        mapping = row._mapping
        grant = _row_to_grant(row)

        reason: str | None = None
        if mapping["g_code_challenge"] is None:
            reason = "authorization code replayed"
        elif grant.revoked_at is not None:
            reason = "grant revoked"
        elif mapping["g_code_expires_at"] is None or mapping["g_code_expires_at"] <= mapping["db_now"]:
            reason = "authorization code expired"
        elif grant.client_id != client_id:
            reason = "client_id mismatch"
        elif grant.redirect_uri != redirect_uri:
            reason = "redirect_uri mismatch"
        elif public_id is not None and grant.public_id != public_id:
            reason = "resource mismatch"
        elif not mapping["exposure_enabled"] or mapping["exposure_public_id"] != grant.public_id:
            reason = "exposure disabled or re-created"
        elif not pkce_s256_matches(verifier=code_verifier, challenge=mapping["g_code_challenge"]):
            reason = "PKCE verification failed"

        if reason is None:
            try:
                permissions = await authorize(grant, session)
            except GrantAuthorizationError as exc:
                authorization_error = exc
                if not exc.retryable:
                    reason = "upstream authorization rejected"
            else:
                updated = await session.execute(
                    sa_text(
                        "UPDATE agent_mcp_grants g SET user_permissions = CAST(:permissions AS jsonb), "  # noqa: S608  # QRY-5[module-constant]: `_GRANT_SELECT` is the module column list built from the fixed `_GRANT_COLUMNS` tuple
                        "code_challenge = NULL, code_expires_at = NULL, "
                        "refresh_token_hash = :refresh_token_hash, previous_refresh_token_hash = NULL, "
                        "refresh_expires_at = now() + make_interval(secs => CAST(:refresh_ttl_seconds AS integer)), "
                        "last_used_at = now() "
                        f"WHERE g.id = :id RETURNING {_GRANT_SELECT}"  # nosec B608 - column list is a module constant
                    ),
                    {
                        "id": grant.id,
                        "permissions": json.dumps(list(permissions)),
                        "refresh_token_hash": refresh_token_hash,
                        "refresh_ttl_seconds": refresh_ttl_seconds,
                    },
                )
                return _row_to_grant(updated.one())

        if reason is not None:
            await session.execute(
                sa_text(
                    "UPDATE agent_mcp_grants SET code_challenge = NULL, code_expires_at = NULL, "
                    "revoked_at = COALESCE(revoked_at, now()), upstream_refresh_token_encrypted = NULL WHERE id = :id"
                ),
                {"id": grant.id},
            )
    if authorization_error is not None:
        raise authorization_error
    assert reason is not None
    # Raise only after the transaction commits: raising inside the write scope would roll back the revocation.
    logger.warning(
        f"Agent MCP authorization code rejected: {reason}",
        event="agent_mcp.oauth.code_rejected",
        data={"grant_id": grant.id, "reason": reason},
    )
    raise GrantRejected(reason)


async def rotate_refresh_token(
    *,
    refresh_token_hash: str,
    client_id: str,
    public_id: str | None,
    new_refresh_token_hash: str,
    refresh_ttl_seconds: int,
    authorize: GrantAuthorizer,
) -> AgentMcpGrant:
    """Rotate a refresh token, re-checking that the grant's exposure is still enabled at the same URL.

    ``public_id`` is the resource the client asked for, or ``None`` when it sent none. Presenting an already
    rotated token, a token for another client, or a token whose exposure was disabled or re-created revokes the
    grant. Credential failures raise ``GrantRejected``. Fresh authority is required under the same row lock:
    permanent denial revokes the grant; a retryable failure preserves the client's refresh token and any rotated
    upstream credential. Authority failures raise ``GrantAuthorizationError`` after the transaction commits.
    """
    authorization_error: GrantAuthorizationError | None = None
    # Owns its transaction: a revocation must commit before this raises.
    async with tenant_write_scope(None) as session:
        result = await session.execute(
            sa_text(
                _LOCK_GRANT_WITH_EXPOSURE
                + "WHERE g.refresh_token_hash = :hash OR g.previous_refresh_token_hash = :hash "
                "FOR UPDATE OF g"
            ),
            {"hash": refresh_token_hash},
        )
        row = result.first()
        if row is None:
            raise GrantRejected("unknown refresh token")
        mapping = row._mapping
        grant = _row_to_grant(row)

        reason: str | None = None
        revoke = True
        if grant.revoked_at is not None:
            reason = "grant revoked"
        elif mapping["g_refresh_token_hash"] != refresh_token_hash:
            reason = "rotated refresh token reused"
        elif grant.refresh_expires_at is None or grant.refresh_expires_at <= mapping["db_now"]:
            reason = "refresh token expired"
        elif grant.client_id != client_id:
            reason = "client_id mismatch"
        elif not mapping["exposure_enabled"] or mapping["exposure_public_id"] != grant.public_id:
            reason = "exposure disabled or re-created"
        elif public_id is not None and public_id != grant.public_id:
            reason = "resource mismatch"
            revoke = False

        if reason is None:
            try:
                permissions = await authorize(grant, session)
            except GrantAuthorizationError as exc:
                authorization_error = exc
                if not exc.retryable:
                    reason = "upstream authorization rejected"
            else:
                updated = await session.execute(
                    sa_text(
                        "UPDATE agent_mcp_grants g SET user_permissions = CAST(:permissions AS jsonb), "  # noqa: S608  # QRY-5[module-constant]: `_GRANT_SELECT` is the module column list built from the fixed `_GRANT_COLUMNS` tuple
                        "previous_refresh_token_hash = g.refresh_token_hash, "
                        "refresh_token_hash = :new_hash, "
                        "refresh_expires_at = now() + make_interval(secs => CAST(:refresh_ttl_seconds AS integer)), "
                        "last_used_at = now() "
                        f"WHERE g.id = :id RETURNING {_GRANT_SELECT}"  # nosec B608 - column list is a module constant
                    ),
                    {
                        "id": grant.id,
                        "permissions": json.dumps(list(permissions)),
                        "new_hash": new_refresh_token_hash,
                        "refresh_ttl_seconds": refresh_ttl_seconds,
                    },
                )
                return _row_to_grant(updated.one())

        if reason is not None and revoke:
            await session.execute(
                sa_text(
                    "UPDATE agent_mcp_grants SET revoked_at = COALESCE(revoked_at, now()), "
                    "upstream_refresh_token_encrypted = NULL WHERE id = :id"
                ),
                {"id": grant.id},
            )
    if authorization_error is not None:
        raise authorization_error
    assert reason is not None
    # Raise only after the transaction commits: raising inside the write scope would roll back the revocation.
    logger.warning(
        f"Agent MCP refresh token rejected: {reason}",
        event="agent_mcp.oauth.refresh_rejected",
        data={"grant_id": grant.id, "reason": reason, "revoked": revoke},
    )
    raise GrantRejected(reason)


@dataclass(frozen=True, slots=True)
class RevokedGrant:
    grant_id: str
    # The stored upstream credential as it was before revocation cleared it, so the caller can end the upstream session.
    upstream_refresh_token_encrypted: str | None


_REVOKE_RETURNING_OLD_UPSTREAM = (
    "WITH target AS (SELECT id, upstream_refresh_token_encrypted AS upstream FROM agent_mcp_grants "
    "WHERE {where} AND revoked_at IS NULL FOR UPDATE) "
    "UPDATE agent_mcp_grants g SET revoked_at = now(), upstream_refresh_token_encrypted = NULL "
    "FROM target WHERE g.id = target.id RETURNING g.id AS id, target.upstream AS upstream"
)


async def _revoke_where(
    where: str, params: dict[str, Any], *, session: AsyncSession | None = None
) -> RevokedGrant | None:
    async with tenant_write_scope(session) as scoped:
        result = await scoped.execute(
            sa_text(_REVOKE_RETURNING_OLD_UPSTREAM.format(where=where)),  # nosec B608 - fixed module predicates
            params,
        )
        row = result.first()
    if row is None:
        return None
    return RevokedGrant(grant_id=str(row._mapping["id"]), upstream_refresh_token_encrypted=row._mapping["upstream"])


async def revoke_grant_by_refresh_token(*, refresh_token_hash: str, client_id: str) -> RevokedGrant | None:
    """RFC 7009 revocation by refresh token (current or rotated). Only the owning client may revoke."""
    return await _revoke_where(
        "(refresh_token_hash = :hash OR previous_refresh_token_hash = :hash) AND client_id = :client_id",
        {"hash": refresh_token_hash, "client_id": client_id},
    )


async def revoke_grant(*, grant_id: str, client_id: str) -> RevokedGrant | None:
    """Revoke a grant by id (RFC 7009 revocation of an access token). Only the owning client may revoke."""
    return await _revoke_where(
        "id = :grant_id AND client_id = :client_id", {"grant_id": grant_id, "client_id": client_id}
    )


async def get_upstream_refresh_token(grant_id: str, *, session: AsyncSession) -> str | None:
    """Lock and read an unrevoked grant's credential inside the caller's refresh transaction."""
    result = await session.execute(
        sa_text(
            "SELECT upstream_refresh_token_encrypted FROM agent_mcp_grants "
            "WHERE id = :grant_id AND revoked_at IS NULL FOR UPDATE"
        ),
        {"grant_id": grant_id},
    )
    row = result.first()
    return row._mapping["upstream_refresh_token_encrypted"] if row is not None else None


async def replace_upstream_refresh_token(*, grant_id: str, replacement: str | None, session: AsyncSession) -> None:
    """Replace a credential while the caller holds the grant row lock."""
    await session.execute(
        sa_text("UPDATE agent_mcp_grants SET upstream_refresh_token_encrypted = :replacement WHERE id = :grant_id"),
        {"grant_id": grant_id, "replacement": replacement},
    )


@dataclass(frozen=True, slots=True)
class AgentMcpConnectedApp:
    id: str
    agent_id: str
    agent_name: str
    client_id: str
    client_name: str | None
    scope: str
    created_at: datetime
    last_used_at: datetime


_CONNECTED_APPS_SELECT = (
    "SELECT g.id, g.agent_id, a.name AS agent_name, g.client_id, g.client_name, g.scope, "
    "g.created_at, g.last_used_at FROM agent_mcp_grants g JOIN agents a ON a.id = g.agent_id "
    "WHERE g.user_id = :user_id AND g.revoked_at IS NULL "
)
_CONNECTED_APPS_ORDER = "ORDER BY g.created_at DESC, g.id DESC LIMIT :limit"
_CONNECTED_APPS_SQL = _CONNECTED_APPS_SELECT + _CONNECTED_APPS_ORDER
_CONNECTED_APPS_AFTER_SQL = (
    _CONNECTED_APPS_SELECT + "AND (g.created_at, g.id) < (:after_created_at, :after_id) " + _CONNECTED_APPS_ORDER
)


async def list_user_connected_apps(
    *,
    user_id: str,
    limit: int,
    after: tuple[datetime, str] | None = None,
    legacy_offset: int = 0,
    session: AsyncSession | None = None,
) -> list[AgentMcpConnectedApp]:
    """One bounded keyset query, newest first; no OAuth credentials or other users' grants leave this boundary."""
    params: dict[str, object] = {"user_id": user_id, "limit": limit, "legacy_offset": legacy_offset}
    if after is not None:
        params.update({"after_created_at": after[0], "after_id": after[1]})
    async with tenant_session_scope(session) as scoped:
        rows = (
            await scoped.execute(
                sa_text(
                    (_CONNECTED_APPS_SQL if after is None else _CONNECTED_APPS_AFTER_SQL)
                    + legacy_offset_sql(legacy_offset)
                ),
                params,
            )
        ).all()
    return [AgentMcpConnectedApp(**row._mapping) for row in rows]


async def revoke_user_connected_app(*, grant_id: str, user_id: str) -> RevokedGrant | None:
    """Revoke only the caller's grant, atomically clearing its upstream credential."""
    return await _revoke_where("id = :grant_id AND user_id = :user_id", {"grant_id": grant_id, "user_id": user_id})
