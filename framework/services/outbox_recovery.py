"""Content-free parked-entry inspection and one audited retry for declared safe handlers."""

from datetime import datetime
from typing import Literal, TypedDict
from uuid import UUID

import sqlalchemy as sa

from framework.database.bounded_transaction import TimeoutProfile, apply_profile
from framework.database.connection import get_async_session, require_resolved_tenant_name
from framework.identity.principal import PrincipalKind
from framework.security.redaction import redact_text
from framework.services.admin_audit_log_service import record_audit_event_in_session
from framework.services.outbox_service import get_outbox_retry_policy, get_registered_handlers


class OutboxRecoveryNotFound(ValueError):
    pass


class OutboxRecoveryConflict(ValueError):
    pass


def _retry_allowed(handler: str, error: str | None) -> bool:
    return (
        handler in get_registered_handlers()
        and get_outbox_retry_policy(handler).operator_retry
        and isinstance(error, str)
        and error.startswith("retry_exhausted:")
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


async def list_parked_outbox(*, limit: int = 50, after: UUID | None = None) -> ParkedOutboxPage:
    require_resolved_tenant_name()
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("Outbox list limit must be between 1 and 100")
    cursor_clause = "AND id>:after" if after is not None else ""
    async with get_async_session() as session:
        rows = (
            (
                await session.execute(
                    sa.text(f"""
            SELECT id,handler,attempts,created_at,
                CASE WHEN last_error LIKE 'retry_exhausted:%' THEN 'retry_exhausted' ELSE 'terminal' END AS reason,
                last_error LIKE 'retry_exhausted:%' AS exhausted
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
                "reason": r["reason"],
                "max_attempts": get_outbox_retry_policy(r["handler"]).max_attempts,
                "retry_allowed": _retry_allowed(r["handler"], "retry_exhausted:" if r["exhausted"] else None),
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
) -> None:
    tenant = require_resolved_tenant_name()
    if type(expected_attempts) is not int or expected_attempts < 0:
        raise ValueError("expected_attempts must be a non-negative integer")
    if type(reason) is not str or not reason.strip() or len(reason) > 1000:
        raise ValueError("A nonempty retry reason of at most 1000 characters is required")
    async with get_async_session() as session:
        await apply_profile(session, TimeoutProfile.QUEUE_CLAIM)
        row = (
            (
                await session.execute(
                    sa.text("""
            SELECT handler,attempts,last_error,next_retry_at='infinity'::timestamptz AS parked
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
        if (
            not row["parked"]
            or row["attempts"] != expected_attempts
            or not _retry_allowed(row["handler"], row["last_error"])
        ):
            raise OutboxRecoveryConflict("Entry changed or does not permit operator retry")
        # Keep payload, issuer and lifetime attempts. A failed operator retry
        # parks immediately again; it does not grant a fresh automatic budget.
        await session.execute(
            sa.text("""UPDATE persistence_outbox SET next_retry_at=now(),
                    last_error='operator_retry: '||left(last_error,980) WHERE id=:id"""),
            {"id": entry_id},
        )
        await record_audit_event_in_session(
            session,
            tenant_name=tenant,
            actor_user_id=actor_id,
            actor_principal_kind=actor_kind,
            action="outbox.retry",
            resource_type="outbox",
            resource_id=str(entry_id),
            before={"handler": row["handler"], "attempts": row["attempts"], "reason": "retry_exhausted"},
            after={"next_attempt": row["attempts"] + 1, "reason": redact_text(reason)},
        )
        await session.commit()
