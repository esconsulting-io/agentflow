"""Persistence for OAuth grants issued for agent MCP servers (tenant ``agent_mcp_grants`` table).

A grant is one user's consent for one client to use one exposed agent URL. It starts with a single-use authorization
code and, once that code is redeemed, holds a rotating refresh token. Every function here runs against the tenant
database the caller has already bound with ``set_current_tenant``. Reads and single-statement writes join a caller's
session when given one (QRY-1). Code redemption and refresh rotation own their transaction, because a revocation must
commit before they raise. Upstream refresh primitives share the caller's transaction so its row lock covers the
external token rotation.

``user_id`` is unique only at ``login_issuer``, the identity provider that signed the user in. A grant of one issuer is
never listed, revoked, exchanged, renewed or used for another issuer's user with the same id. ``login_issuer`` is
``None`` on a grant made before it was recorded, or whose tokens name another trusted issuer (only the deprecated Auth0
settings accept those). Nothing infers it from configuration: exchanging the code or renewing records it, once the
configured provider has renewed the grant's own sign-in for the same user.

A redeemed code keeps its hash (with ``code_challenge`` cleared) so a replay is recognised and revokes the grant
(RFC 6749 §4.1.2). A rotated refresh token is kept as ``previous_refresh_token_hash`` so presenting it again revokes
the grant (OAuth 2.1 refresh-token rotation).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
import json
from typing import Any, Literal

from sqlalchemy import text as sa_text
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.agent_mcp.contract import INBOX_SCOPE, McpResource
from agentflow_core.agent_mcp.exposure_service import AgentMcpExposure, _row_to_exposure
from agentflow_core.agent_mcp.tokens import pkce_s256_matches
from agentflow_core.config.settings import settings
from agentflow_core.database.connection import tenant_session_scope, tenant_write_scope
from agentflow_core.database.legacy_offset import legacy_offset_sql
from agentflow_core.observability.enhanced_logger import get_logger

logger = get_logger()

_GRANT_COLUMNS = (
    "id",
    "resource_kind",
    "agent_id",
    "public_id",
    "user_id",
    "login_issuer",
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
    resource_kind: Literal["agent", "inbox"]
    agent_id: str | None
    public_id: str | None
    user_id: str
    login_issuer: str | None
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


@dataclass(frozen=True, slots=True)
class GrantAuthority:
    """What the identity provider just confirmed about a grant's user."""

    permissions: tuple[str, ...]
    # The configured issuer, proven by a token it signed for the grant's user; None when the token named another one.
    login_issuer: str | None


GrantAuthorizer = Callable[[AgentMcpGrant, AsyncSession], Awaitable[GrantAuthority]]


def _row_to_grant(row: Any) -> AgentMcpGrant:
    mapping = row._mapping
    permissions = mapping["g_user_permissions"]
    if not isinstance(permissions, list) or not all(isinstance(item, str) for item in permissions):
        raise ValueError("agent_mcp_grants.user_permissions must be a JSON array of strings")
    return AgentMcpGrant(
        id=mapping["g_id"],
        resource_kind=mapping["g_resource_kind"],
        agent_id=mapping["g_agent_id"],
        public_id=mapping["g_public_id"],
        user_id=mapping["g_user_id"],
        login_issuer=mapping["g_login_issuer"],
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


async def has_active_inbox_grant(
    *, grant_id: str, user_id: str, client_id: str, login_issuer: str, session: AsyncSession | None = None
) -> bool:
    """Verify the live connection in one tenant-scoped lookup without loading a full grant."""
    async with tenant_session_scope(session) as scoped:
        scope = await scoped.scalar(
            sa_text(
                "SELECT scope FROM agent_mcp_grants WHERE id = :grant_id AND resource_kind = 'inbox' "
                "AND revoked_at IS NULL AND user_id = :user_id AND client_id = :client_id AND login_issuer = :issuer"
            ),
            {"grant_id": grant_id, "user_id": user_id, "client_id": client_id, "issuer": login_issuer},
        )
    return scope is not None and INBOX_SCOPE in scope.split()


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
    grant_id: str,
    public_id: str | None,
    agent_id: str | None,
    user_id: str,
    login_issuer: str | None,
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

    An inbox grant has no exposure. An agent grant is inserted only while the exposure is enabled at its
    original public URL. Returns ``None`` if the exposure changed or the same consent was already used.
    """
    async with tenant_write_scope(session) as scoped:
        result = await scoped.execute(
            sa_text(
                "INSERT INTO agent_mcp_grants "
                "(id, resource_kind, agent_id, public_id, user_id, login_issuer, user_email, user_name, "
                "user_permissions, client_id, client_name, redirect_uri, scope, code_hash, code_challenge, "
                "code_expires_at, "
                "upstream_refresh_token_encrypted) "
                "SELECT :id, CAST(:kind AS varchar), CAST(:agent_id AS varchar), CAST(:public_id AS varchar), "
                ":user_id, :login_issuer, :user_email, :user_name, "
                "CAST(:user_permissions AS jsonb), :client_id, :client_name, :redirect_uri, :scope, :code_hash, "
                ":code_challenge, now() + make_interval(secs => CAST(:code_ttl_seconds AS integer)), "
                ":upstream_refresh_token_encrypted "
                "WHERE :kind = 'inbox' OR EXISTS (SELECT 1 FROM agent_mcp_exposures e "
                "WHERE e.agent_id = :agent_id AND e.public_id = :public_id AND e.enabled) "
                "ON CONFLICT (id) DO NOTHING RETURNING id"
            ),
            {
                "id": grant_id,
                "kind": "inbox" if public_id is None else "agent",
                "agent_id": agent_id,
                "public_id": public_id,
                "user_id": user_id,
                "login_issuer": login_issuer,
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
    "FROM agent_mcp_grants g LEFT JOIN agent_mcp_exposures e ON e.agent_id = g.agent_id "
)


async def redeem_authorization_code(
    *,
    code_hash: str,
    client_id: str,
    redirect_uri: str,
    resource: McpResource | None,
    code_verifier: str,
    refresh_token_hash: str,
    refresh_ttl_seconds: int,
    authorize: GrantAuthorizer,
) -> AgentMcpGrant:
    """Exchange an authorization code for the grant's first refresh token, in one transaction.

    ``resource`` is the target the client named, or ``None`` when it sent none. Known replayed or invalid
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
        if grant.resource_kind == "inbox" and not settings.DECISION_INBOX_ENABLED:
            raise GrantRejected("inbox disabled")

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
        elif resource is not None and resource.public_id != grant.public_id:
            reason = "resource mismatch"
        elif grant.resource_kind == "agent" and (
            not mapping["exposure_enabled"] or mapping["exposure_public_id"] != grant.public_id
        ):
            reason = "exposure disabled or re-created"
        elif not pkce_s256_matches(verifier=code_verifier, challenge=mapping["g_code_challenge"]):
            reason = "PKCE verification failed"

        if reason is None:
            try:
                authority = await authorize(grant, session)
            except GrantAuthorizationError as exc:
                authorization_error = exc
                if not exc.retryable:
                    reason = "upstream authorization rejected"
            else:
                updated = await session.execute(
                    sa_text(
                        "UPDATE agent_mcp_grants g SET user_permissions = CAST(:permissions AS jsonb), "  # noqa: S608  # QRY-5[module-constant]: `_GRANT_SELECT` is the module column list built from the fixed `_GRANT_COLUMNS` tuple
                        "login_issuer = COALESCE(g.login_issuer, :login_issuer), "
                        "code_challenge = NULL, code_expires_at = NULL, "
                        "refresh_token_hash = :refresh_token_hash, previous_refresh_token_hash = NULL, "
                        "refresh_expires_at = now() + make_interval(secs => CAST(:refresh_ttl_seconds AS integer)), "
                        "last_used_at = now() "
                        f"WHERE g.id = :id RETURNING {_GRANT_SELECT}"  # nosec B608 - column list is a module constant
                    ),
                    {
                        "id": grant.id,
                        "permissions": json.dumps(list(authority.permissions)),
                        "login_issuer": authority.login_issuer,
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
    resource: McpResource | None,
    requested_scope: str | None = None,
    login_issuer: str,
    new_refresh_token_hash: str,
    refresh_ttl_seconds: int,
    authorize: GrantAuthorizer,
) -> AgentMcpGrant:
    """Rotate a refresh token, re-checking that the grant's exposure is still enabled at the same URL.

    ``resource`` is the target the client asked for, or ``None`` when it sent none. Presenting an already
    rotated token, a token for another client, or a token whose exposure was disabled or re-created revokes the
    grant. Otherwise a grant of an identity provider other than the configured ``login_issuer`` is refused but kept, so
    that restoring the provider's settings restores the connection. Credential failures raise ``GrantRejected``. Fresh
    authority is required under the same row lock: permanent denial revokes the grant; a retryable failure preserves
    the client's refresh token and any rotated upstream credential. Authority failures raise
    ``GrantAuthorizationError`` after the transaction commits.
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
        if grant.resource_kind == "inbox" and not settings.DECISION_INBOX_ENABLED:
            raise GrantRejected("inbox disabled")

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
        elif grant.resource_kind == "agent" and (
            not mapping["exposure_enabled"] or mapping["exposure_public_id"] != grant.public_id
        ):
            reason = "exposure disabled or re-created"
        elif resource is not None and resource.public_id != grant.public_id:
            reason = "resource mismatch"
            revoke = False
        elif requested_scope is not None and (INBOX_SCOPE in requested_scope.split()) != (
            grant.resource_kind == "inbox"
        ):
            reason = "scope mismatch"
            revoke = False
        elif grant.login_issuer is not None and grant.login_issuer != login_issuer:
            reason = "login issuer mismatch"
            revoke = False

        if reason is None:
            try:
                authority = await authorize(grant, session)
            except GrantAuthorizationError as exc:
                authorization_error = exc
                if not exc.retryable:
                    reason = "upstream authorization rejected"
            else:
                updated = await session.execute(
                    sa_text(
                        "UPDATE agent_mcp_grants g SET user_permissions = CAST(:permissions AS jsonb), "  # noqa: S608  # QRY-5[module-constant]: `_GRANT_SELECT` is the module column list built from the fixed `_GRANT_COLUMNS` tuple
                        "login_issuer = COALESCE(g.login_issuer, :login_issuer), "
                        "previous_refresh_token_hash = g.refresh_token_hash, "
                        "refresh_token_hash = :new_hash, "
                        "refresh_expires_at = now() + make_interval(secs => CAST(:refresh_ttl_seconds AS integer)), "
                        "last_used_at = now() "
                        f"WHERE g.id = :id RETURNING {_GRANT_SELECT}"  # nosec B608 - column list is a module constant
                    ),
                    {
                        "id": grant.id,
                        "permissions": json.dumps(list(authority.permissions)),
                        "login_issuer": authority.login_issuer,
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
    login_issuer: str | None
    # The stored upstream credential as it was before revocation cleared it, so the caller can end the upstream session.
    upstream_refresh_token_encrypted: str | None


_REVOKE_RETURNING_OLD_UPSTREAM = (
    "WITH target AS (SELECT g.id, g.upstream_refresh_token_encrypted AS upstream FROM agent_mcp_grants g "
    "WHERE {where} AND g.revoked_at IS NULL FOR UPDATE) "
    "UPDATE agent_mcp_grants g SET revoked_at = now(), upstream_refresh_token_encrypted = NULL "
    "FROM target WHERE g.id = target.id RETURNING g.id AS id, g.login_issuer AS login_issuer, "
    "target.upstream AS upstream"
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
    return RevokedGrant(
        grant_id=str(row._mapping["id"]),
        login_issuer=row._mapping["login_issuer"],
        upstream_refresh_token_encrypted=row._mapping["upstream"],
    )


async def revoke_grant_by_refresh_token(*, refresh_token_hash: str, client_id: str) -> RevokedGrant | None:
    """RFC 7009 revocation by refresh token (current or rotated). Only the owning client may revoke."""
    return await _revoke_where(
        "(g.refresh_token_hash = :hash OR g.previous_refresh_token_hash = :hash) AND g.client_id = :client_id",
        {"hash": refresh_token_hash, "client_id": client_id},
    )


async def revoke_grant(*, grant_id: str, client_id: str) -> RevokedGrant | None:
    """Revoke a grant by id (RFC 7009 revocation of an access token). Only the owning client may revoke."""
    return await _revoke_where(
        "g.id = :grant_id AND g.client_id = :client_id", {"grant_id": grant_id, "client_id": client_id}
    )


async def get_upstream_refresh_token(grant_id: str, *, login_issuer: str, session: AsyncSession) -> str | None:
    """Lock and read an unrevoked grant's credential inside the caller's refresh transaction.

    ``login_issuer`` is the provider the credential would be sent to: another provider's credential is never returned.
    """
    result = await session.execute(
        sa_text(
            "SELECT upstream_refresh_token_encrypted FROM agent_mcp_grants "
            "WHERE id = :grant_id AND revoked_at IS NULL "
            "AND (login_issuer = :login_issuer OR (resource_kind = 'agent' AND login_issuer IS NULL)) FOR UPDATE"
        ),
        {"grant_id": grant_id, "login_issuer": login_issuer},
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
class GrantOwner:
    """The signed-in user whose grants a request may reach."""

    user_id: str
    login_issuer: str
    # Whether a grant that records no issuer counts as this user's. See ``accepts_unrecorded_login_issuer``.
    include_unrecorded: bool


_OWNED = (
    "g.user_id = :user_id AND (g.login_issuer = :login_issuer "
    "OR (g.resource_kind = 'agent' AND g.login_issuer IS NULL AND :include_unrecorded))"
)


def _owner_params(owner: GrantOwner) -> dict[str, object]:
    return {
        "user_id": owner.user_id,
        "login_issuer": owner.login_issuer,
        "include_unrecorded": owner.include_unrecorded,
    }


@dataclass(frozen=True, slots=True)
class AgentMcpConnectedApp:
    id: str
    resource_kind: Literal["agent", "inbox"]
    agent_id: str | None
    agent_name: str
    client_id: str
    client_name: str | None
    scope: str
    created_at: datetime
    last_used_at: datetime


_CONNECTED_APPS_SELECT = (
    "SELECT g.id, g.resource_kind, g.agent_id, "  # noqa: S608  # QRY-5[module-constant]: `_OWNED` is a fixed predicate whose values are bind parameters
    "CASE WHEN g.resource_kind = 'inbox' THEN 'Decision inbox' ELSE a.name END AS agent_name, "
    "g.client_id, g.client_name, g.scope, g.created_at, g.last_used_at "
    "FROM agent_mcp_grants g LEFT JOIN agents a ON a.id = g.agent_id "
    f"WHERE {_OWNED} AND g.revoked_at IS NULL AND (a.id IS NOT NULL OR (:inbox AND g.resource_kind = 'inbox')) "
)
_CONNECTED_APPS_ORDER = "ORDER BY g.created_at DESC, g.id DESC LIMIT :limit"
_CONNECTED_APPS_SQL = _CONNECTED_APPS_SELECT + _CONNECTED_APPS_ORDER
_CONNECTED_APPS_AFTER_SQL = (
    _CONNECTED_APPS_SELECT + "AND (g.created_at, g.id) < (:after_created_at, :after_id) " + _CONNECTED_APPS_ORDER
)


async def list_user_connected_apps(
    *,
    owner: GrantOwner,
    limit: int,
    after: tuple[datetime, str] | None = None,
    legacy_offset: int = 0,
    session: AsyncSession | None = None,
) -> list[AgentMcpConnectedApp]:
    """One bounded keyset query, newest first; no OAuth credentials or other users' grants leave this boundary."""
    params = {
        **_owner_params(owner),
        "limit": limit,
        "legacy_offset": legacy_offset,
        "inbox": settings.DECISION_INBOX_ENABLED,
    }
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


async def revoke_user_connected_app(*, grant_id: str, owner: GrantOwner) -> RevokedGrant | None:
    """Revoke only the caller's grant, atomically clearing its upstream credential."""
    return await _revoke_where(f"g.id = :grant_id AND {_OWNED}", {"grant_id": grant_id, **_owner_params(owner)})
