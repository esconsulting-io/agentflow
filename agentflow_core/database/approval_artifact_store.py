"""Pending tool-approval reads, paged in SQL by keyset: a store module of functions, not database methods."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import and_, case, cast, false, func, literal, select, tuple_
from sqlalchemy.dialects.postgresql import TIMESTAMP
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.database import row_mapping
from agentflow_core.database.base import PendingApprovalArtifactPage, PendingApprovalPosition
from agentflow_core.database.migration_models import ArtifactInstance
from agentflow_core.utils.db_session import session_scope

if TYPE_CHECKING:
    from agentflow_core.database.postgresql import PostgreSQLSessionPool


async def list_pending_approval_artifacts(
    db: PostgreSQLSessionPool,
    artifact_type: str,
    *,
    status: str,
    approver_id: str | None,
    tool_name: str | None,
    conversation_id: str | None,
    include_expired: bool,
    limit: int | None,
    after: PendingApprovalPosition | None,
    include_counts: bool,
    session: AsyncSession | None = None,
) -> PendingApprovalArtifactPage:
    """Approvals in ``status`` matching the filters, escalated first and newest first, after ``after``.

    Status, approver, tool and expiry are SQL predicates on the approval JSON, so the read is bounded by the
    page (``limit``) rather than the tenant's approval history. With ``include_counts`` the totals cover every
    match regardless of the page; otherwise they are zero.
    """
    content, state = ArtifactInstance.content, ArtifactInstance.state
    escalated = func.coalesce(state["escalated"].as_boolean(), false())
    expires_at = cast(
        case((escalated, state["expires_at"].astext), else_=content["expires_at"].astext),
        TIMESTAMP(timezone=True),
    )
    requested_at = cast(content["timestamp"].astext, TIMESTAMP(timezone=True))
    # Byte order, so the keyset agrees with the process-local requests the manager merges in Python.
    approval_id = ArtifactInstance.id.collate("C")
    expired = and_(expires_at.is_not(None), expires_at < func.now())
    filters: list[Any] = [
        ArtifactInstance.artifact_type == artifact_type,
        ArtifactInstance.draft_owner_call_id.is_(None),
        state["status"].astext == status,
    ]
    if approver_id is not None:
        filters.append(content["user_id"].astext == approver_id)
    if tool_name is not None:
        filters.append(func.lower(content["tool_name"].astext) == tool_name.lower())
    if conversation_id is not None:
        filters.append(ArtifactInstance.conversation_id == conversation_id)
    if not include_expired:
        filters.append(~expired)
    try:
        async with session_scope(db, session) as read_session:
            total = expired_total = 0
            if include_counts:
                counts = (
                    await read_session.execute(
                        select(func.count(), func.count().filter(expired)).select_from(ArtifactInstance).where(*filters)
                    )
                ).one()
                total, expired_total = int(counts[0]), int(counts[1])
            stmt = select(ArtifactInstance).where(*filters)
            if after is not None:
                stmt = stmt.where(
                    tuple_(escalated, requested_at, approval_id)
                    < tuple_(
                        literal(after.escalated), literal(after.timestamp, TIMESTAMP(timezone=True)), literal(after.id)
                    )
                )
            stmt = stmt.order_by(escalated.desc(), requested_at.desc(), approval_id.desc())
            if limit is not None:
                stmt = stmt.limit(limit)
            artifacts = (await read_session.execute(stmt)).scalars().all()
            return PendingApprovalArtifactPage(
                artifacts=[row_mapping.artifact_to_data(artifact) for artifact in artifacts],
                total=total,
                expired=expired_total,
            )
    except SQLAlchemyError as e:
        e.add_note("Failed to list pending approval artifacts")
        raise
