"""Connection lifecycle events in ``admin_audit_events``.

Every lifecycle change of a member's connection is written in the transaction that makes the change, so the
audit trail and the connection row cannot disagree: ``connection.connected``, ``connection.refreshed``,
``connection.needs_reauth`` and ``connection.disconnected``. ``connection.revocation_failed`` follows a
committed disconnect whose provider revocation did not succeed. Events carry no token material.

The actor is the member who owns the connection: in interactive runs every lifecycle change happens on that
member's own request or tool call.
"""

from __future__ import annotations

from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.connections.store import ConnectionRecord
from agentflow_core.database.admin_audit_store import record_audit_event_in_session
from agentflow_core.database.connection import get_current_tenant

ConnectionLifecycleAction = Literal[
    "connection.connected",
    "connection.refreshed",
    "connection.needs_reauth",
    "connection.disconnected",
    "connection.revocation_failed",
]
CONNECTION_AUDIT_RESOURCE_TYPE = "connection"


async def record_connection_lifecycle_event(
    session: AsyncSession,
    *,
    record: ConnectionRecord,
    action: ConnectionLifecycleAction,
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
) -> None:
    """Write one lifecycle event for a member's connection in the caller's transaction. Callers commit."""
    tenant = get_current_tenant()
    if not tenant:
        raise RuntimeError("Connection lifecycle events require a tenant context")
    if record.owner_kind != "user" or record.owner_user_id is None:
        raise ValueError(f"Connection {record.id} is not a member's connection")
    await record_audit_event_in_session(
        session,
        tenant_name=tenant,
        actor_user_id=record.owner_user_id,
        actor_principal_kind="human",
        action=action,
        resource_type=CONNECTION_AUDIT_RESOURCE_TYPE,
        resource_id=record.id,
        before=before,
        after=after,
    )


__all__ = ["CONNECTION_AUDIT_RESOURCE_TYPE", "ConnectionLifecycleAction", "record_connection_lifecycle_event"]
