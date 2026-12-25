"""Admin mutation audit log persistence."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
from typing import TYPE_CHECKING, Any
import uuid

import sqlalchemy as sa

from agentflow_core.database.connection import get_database
from agentflow_core.database.legacy_offset import legacy_offset_sql
from agentflow_core.identity.plugin_adapter import plugin_principal_type
from agentflow_core.utils.db_session import session_scope, write_scope
from agentflow_core.utils.json_types import JsonObject
from agentflow_core.utils.principal_ref import PrincipalKind

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True)
class AdminAuditEvent:
    id: str
    created_at: datetime
    tenant_name: str
    actor_user_id: str
    actor_principal_type: str
    action: str
    resource_type: str
    resource_id: str
    before: dict[str, Any] | None
    after: dict[str, Any] | None


def _json_param(value: dict[str, Any] | None) -> str | None:
    return json.dumps(value, ensure_ascii=False, default=str) if value is not None else None


def _row_to_event(row: Any) -> AdminAuditEvent:
    return AdminAuditEvent(
        id=str(row.id),
        created_at=row.created_at,
        tenant_name=row.tenant_name,
        actor_user_id=row.actor_user_id,
        actor_principal_type=row.actor_principal_type,
        action=row.action,
        resource_type=row.resource_type,
        resource_id=row.resource_id,
        before=row.before,
        after=row.after,
    )


def _audit_event_filter_clause(
    *,
    resource_type: str | None = None,
    action: str | None = None,
    since: datetime | None = None,
) -> tuple[str, dict[str, Any]]:
    clauses: list[str] = []
    params: dict[str, Any] = {}
    if resource_type is not None:
        clauses.append("resource_type = :resource_type")
        params["resource_type"] = resource_type
    if action is not None:
        clauses.append("action = :action")
        params["action"] = action
    if since is not None:
        clauses.append("created_at >= :since")
        params["since"] = since
    where_clause = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    return where_clause, params


async def record_audit_event(
    *,
    tenant_name: str,
    actor_user_id: str,
    actor_principal_kind: PrincipalKind,
    action: str,
    resource_type: str,
    resource_id: str,
    before: JsonObject | None,
    after: JsonObject | None,
    session: AsyncSession | None = None,
) -> None:
    """Persist one semantic admin/config mutation event; a caller's ``session`` commits it with its mutation."""
    db = await get_database()
    async with write_scope(db, session) as write_session:
        await record_audit_event_in_session(
            write_session,
            tenant_name=tenant_name,
            actor_user_id=actor_user_id,
            actor_principal_kind=actor_principal_kind,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            before=before,
            after=after,
        )


async def record_audit_event_in_session(
    session: Any,
    *,
    tenant_name: str,
    actor_user_id: str,
    actor_principal_kind: PrincipalKind,
    action: str,
    resource_type: str,
    resource_id: str,
    before: JsonObject | None,
    after: JsonObject | None,
) -> None:
    """Write an audit event in the caller's mutation transaction."""
    await session.execute(
        sa.text(
            """
            INSERT INTO admin_audit_events (
                id, tenant_name, actor_user_id, actor_principal_type,
                action, resource_type, resource_id, "before", "after"
            ) VALUES (
                CAST(:id AS uuid), :tenant_name, :actor_user_id, :actor_principal_type,
                :action, :resource_type, :resource_id,
                CAST(:before AS jsonb), CAST(:after AS jsonb)
            )
            """
        ),
        {
            "id": str(uuid.uuid4()),
            "tenant_name": tenant_name,
            "actor_user_id": actor_user_id,
            "actor_principal_type": plugin_principal_type(actor_principal_kind),
            "action": action,
            "resource_type": resource_type,
            "resource_id": resource_id,
            "before": _json_param(before),
            "after": _json_param(after),
        },
    )


async def list_audit_events(
    *,
    resource_type: str | None = None,
    action: str | None = None,
    since: datetime | None = None,
    limit: int = 50,
    after: tuple[datetime, str] | None = None,
    legacy_offset: int = 0,
    session: AsyncSession | None = None,
) -> list[AdminAuditEvent]:
    """Newest events first, after the ``(created_at, id)`` keyset position of the previous page's last event."""
    where_clause, params = _audit_event_filter_clause(resource_type=resource_type, action=action, since=since)
    params.update({"limit": limit, "legacy_offset": legacy_offset})
    if after is not None:
        keyset = "(created_at, id) < (:after_created_at, CAST(:after_id AS uuid))"
        where_clause = f"{where_clause} AND {keyset}" if where_clause else f"WHERE {keyset}"
        params.update({"after_created_at": after[0], "after_id": after[1]})

    db = await get_database()
    async with session_scope(db, session) as read_session:
        result = await read_session.execute(
            sa.text(
                f"""
                SELECT id, created_at, tenant_name, actor_user_id, actor_principal_type,
                       action, resource_type, resource_id, "before", "after"
                FROM admin_audit_events
                {where_clause}
                ORDER BY created_at DESC, id DESC
                LIMIT :limit{legacy_offset_sql(legacy_offset)}
                """  # noqa: S608  # QRY-5[sql-builder]: where_clause is _audit_event_filter_clause's fixed literals plus the keyset literal, then the fixed legacy-offset literal; values bound
            ),
            params,
        )
        return [_row_to_event(row) for row in result.fetchall()]


async def count_audit_events(
    *,
    resource_type: str | None = None,
    action: str | None = None,
    since: datetime | None = None,
    session: AsyncSession | None = None,
) -> int:
    where_clause, params = _audit_event_filter_clause(resource_type=resource_type, action=action, since=since)

    db = await get_database()
    async with session_scope(db, session) as read_session:
        result = await read_session.execute(sa.text(f"SELECT COUNT(*) FROM admin_audit_events {where_clause}"), params)  # noqa: S608  # QRY-5[sql-builder]: where_clause comes from _audit_event_filter_clause (fixed clause literals, values bound)
        return int(result.scalar() or 0)


__all__ = [
    "AdminAuditEvent",
    "count_audit_events",
    "list_audit_events",
    "record_audit_event",
    "record_audit_event_in_session",
]
