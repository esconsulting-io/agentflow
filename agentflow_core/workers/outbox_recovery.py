"""Content-free parked-entry inspection and one audited retry for declared safe handlers."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Literal, TypedDict
from uuid import UUID

import sqlalchemy as sa

from agentflow_core.database.admin_audit_store import record_audit_event_in_session
from agentflow_core.database.bounded_transaction import TimeoutProfile, apply_profile
from agentflow_core.database.connection import (
    require_resolved_tenant_name,
    tenant_session_scope,
    tenant_write_scope,
)
from agentflow_core.outbox_service import get_outbox_retry_policy, get_registered_handlers
from agentflow_core.security.redaction import redact_text
from agentflow_core.utils.principal_ref import PrincipalKind

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


class OutboxRecoveryNotFound(ValueError):
    pass


class OutboxRecoveryConflict(ValueError):
    pass


def _retry_allowed(handler: str, state: str) -> bool:
    return (
        handler in get_registered_handlers()
        and get_outbox_retry_policy(handler).operator_retry
        and state == "retry_exhausted"
    )


class ParkedOutboxEntry(TypedDict):
    id: str
    handler: str
    attempts: int
    created_at: datetime
    reason: Literal["retry_exhausted", "terminal"]
    max_attempts: int
    retry_allowed: bool


class ParkedOutboxPage(TypedDict):
    """One keyset page of parked persistence-outbox rows, oldest id first."""

    entries: list[ParkedOutboxEntry]
    next_cursor: str | None


async def list_parked_outbox(
    *, limit: int = 50, after: UUID | None = None, session: AsyncSession | None = None
) -> ParkedOutboxPage:
    require_resolved_tenant_name()
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("Outbox list limit must be between 1 and 100")
    cursor_clause = "AND id>:after" if after is not None else ""
    async with tenant_session_scope(session) as read_session:
        rows = (
            (
                await read_session.execute(
                    sa.text(f"""
            SELECT id,handler,attempts,created_at,state
            FROM persistence_outbox WHERE next_retry_at='infinity'::timestamptz
                {cursor_clause} ORDER BY id LIMIT :limit
        """),  # noqa: S608  # QRY-5[literal-fragment]: cursor_clause is a fixed clause literal; the cursor value is bound
                    {"after": after, "limit": limit},
                )
            )
            .mappings()
            .all()
        )
    return {
        "entries": [
            {
                "id": str(r["id"]),
                "handler": r["handler"],
                "attempts": r["attempts"],
                "created_at": r["created_at"],
                "reason": r["state"],
                "max_attempts": get_outbox_retry_policy(r["handler"]).max_attempts,
                "retry_allowed": _retry_allowed(r["handler"], r["state"]),
            }
            for r in rows
        ],
        "next_cursor": str(rows[-1]["id"]) if len(rows) == limit else None,
    }


async def retry_parked_outbox(
    entry_id: UUID,
    *,
    expected_attempts: int,
    actor_id: str,
    actor_kind: PrincipalKind,
    reason: str,
    session: AsyncSession | None = None,
) -> None:
    """Re-arm one parked entry for a single operator-granted attempt, with its audit event, in one transaction.

    A caller-provided ``session`` joins the caller's open transaction, which then owns the commit and its own
    timeout profile; only an owned transaction applies ``QUEUE_CLAIM`` here.
    """
    tenant = require_resolved_tenant_name()
    if type(expected_attempts) is not int or expected_attempts < 0:
        raise ValueError("expected_attempts must be a non-negative integer")
    if type(reason) is not str or not reason.strip() or len(reason) > 1000:
        raise ValueError("A nonempty retry reason of at most 1000 characters is required")
    owned = session is None
    async with tenant_write_scope(session) as write_session:
        if owned:
            await apply_profile(write_session, TimeoutProfile.QUEUE_CLAIM)
        row = (
            (
                await write_session.execute(
                    sa.text("""
            SELECT handler,attempts,state
            FROM persistence_outbox WHERE id=:id FOR UPDATE
        """),
                    {"id": entry_id},
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            raise OutboxRecoveryNotFound("Outbox entry not found")
        if row["attempts"] != expected_attempts or not _retry_allowed(row["handler"], row["state"]):
            raise OutboxRecoveryConflict("Entry changed or does not permit operator retry")
        # Keep payload, issuer and lifetime attempts. A failed operator retry
        # parks immediately again; it does not grant a fresh automatic budget.
        await write_session.execute(
            sa.text("""UPDATE persistence_outbox SET next_retry_at=now(),state='pending',
                    operator_retried_at=now() WHERE id=:id"""),
            {"id": entry_id},
        )
        await record_audit_event_in_session(
            write_session,
            tenant_name=tenant,
            actor_user_id=actor_id,
            actor_principal_kind=actor_kind,
            action="outbox.retry",
            resource_type="outbox",
            resource_id=str(entry_id),
            before={"handler": row["handler"], "attempts": row["attempts"], "reason": "retry_exhausted"},
            after={"next_attempt": row["attempts"] + 1, "reason": redact_text(reason)},
        )
