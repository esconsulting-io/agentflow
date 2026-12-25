"""Bounded, owned action-status projection for conversation history hydration."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Mapping, Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.database.base import CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES
from agentflow_core.database.connection import get_database
from agentflow_core.database.conversation_grant_store import ConversationGrantStore
from agentflow_core.database.migration_models import (
    BatchJob,
    Conversation,
    ConversationRun,
    IntegrationActionRequest,
    PersistenceOutbox,
)
from agentflow_core.database.outbox_contract import HANDLER_INTEGRATION_CONNECTED_FOLLOW_UP
from agentflow_core.execution.runtime_partition import current_runtime_scope_partition
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.integrations.action_completion import (
    integration_follow_up_call_id,
    integration_follow_up_pending_clause,
)
from agentflow_core.integrations.action_requests import parse_action_request_id


@dataclass(frozen=True)
class IntegrationRequestSnapshot:
    id: str
    entry_ids: tuple[str, ...]
    action_entry_id: str | None
    flow_started: bool
    dismissed: bool
    resolved: bool
    follow_up_pending: bool
    root_call_id: str

    def status(
        self, entry_states: Mapping[str, str]
    ) -> Literal["pending", "connecting", "continuing", "resolved", "dismissed"]:
        if self.dismissed:
            return "dismissed"
        if self.resolved:
            return "continuing" if self.follow_up_pending else "resolved"
        if (
            self.flow_started
            and self.action_entry_id is not None
            and entry_states.get(self.action_entry_id) == "connecting"
        ):
            return "connecting"
        return "pending"


async def load_integration_request_snapshots(
    session: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    agent_id: str,
    request_ids: Sequence[str],
    conversation_id: str | None,
) -> list[IntegrationRequestSnapshot]:
    """One read at 1..500 requests; never expose a row outside its member, agent or conversation grants."""
    if not 1 <= len(request_ids) <= 500:
        raise ValueError("request_ids must contain between 1 and 500 action IDs")
    ids = [parse_action_request_id(value) for value in request_ids]
    if len(set(ids)) != len(ids):
        raise ValueError("request_ids must not contain duplicate action IDs")
    roots = [integration_follow_up_call_id(value) for value in request_ids]
    requested = (
        sa.func.unnest(
            sa.bindparam("request_ids", ids, type_=postgresql.ARRAY(postgresql.UUID(as_uuid=True))),
            sa.bindparam("root_ids", roots, type_=postgresql.ARRAY(sa.Text)),
        )
        .table_valued("id", "root_id")
        .render_derived(name="requested")
    )
    action = IntegrationActionRequest.__table__
    grants = ConversationGrantStore(await get_database())
    source_query = (
        sa.select(
            action.c.id,
            action.c.entries,
            action.c.action_entry_id,
            action.c.action_flow_id,
            action.c.dismissed_at,
            action.c.resolved_at,
            action.c.conversation_id,
            action.c.original_user_seq,
            requested.c.root_id,
            (sa.literal("ia_") + sa.cast(action.c.id, sa.Text)).label("wire_id"),
        )
        .select_from(
            action.join(requested, requested.c.id == action.c.id).join(
                Conversation, Conversation.id == action.c.conversation_id
            )
        )
        .where(
            action.c.user_id == principal.user_id,
            action.c.agent_id == agent_id,
            grants.conversation_grant_exists(user_id=principal.user_id, required_access_level="viewer"),
        )
    )
    partition = current_runtime_scope_partition()
    if partition is not None:
        source_query = source_query.where(Conversation.scope_partition_key == partition)
    if conversation_id is not None:
        source_query = source_query.where(action.c.conversation_id == conversation_id)
    source = source_query.cte("integration_request_source")
    # Materialize each queue projection once: 500 historical cards must not correlate 500 outbox scans.
    resolved = sa.and_(source.c.resolved_at.is_not(None), source.c.dismissed_at.is_(None))
    roots = sa.select(source.c.root_id).where(resolved)
    run = ConversationRun.__table__
    runs = (
        sa.select(
            run.c.root_call_id,
            sa.func.bool_or(run.c.status.in_(CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES)).label("active"),
        )
        .where(run.c.root_call_id.in_(roots))
        .group_by(run.c.root_call_id)
        .cte("integration_request_runs")
        .prefix_with("MATERIALIZED")
    )
    job = BatchJob.__table__
    jobs = (
        sa.select(
            job.c.id, job.c.status.not_in(("completed", "failed", "cancelled", "submission_unknown")).label("active")
        )
        .where(job.c.id.in_(roots))
        .cte("integration_request_jobs")
        .prefix_with("MATERIALIZED")
    )
    outbox = PersistenceOutbox.__table__
    outbox_request = outbox.c.payload["request_id"].astext
    pending_outbox = (
        sa.select(outbox_request.label("request_id"))
        .where(
            outbox.c.handler == HANDLER_INTEGRATION_CONNECTED_FOLLOW_UP,
            outbox.c.next_retry_at < sa.literal_column("'infinity'::timestamptz"),
            outbox_request.in_(sa.select(source.c.wire_id).where(resolved)),
        )
        .group_by(outbox_request)
        .cte("integration_request_outbox")
        .prefix_with("MATERIALIZED")
    )
    pending = integration_follow_up_pending_clause(
        conversation_id=source.c.conversation_id,
        original_user_seq=source.c.original_user_seq,
        root_call_id=source.c.root_id,
        request_id=source.c.wire_id,
        run_exists=runs.c.root_call_id.is_not(None),
        run_active=sa.func.coalesce(runs.c.active, sa.false()),
        job_active=sa.func.coalesce(jobs.c.active, sa.false()),
        outbox_active=pending_outbox.c.request_id.is_not(None),
    )
    statement = sa.select(
        source, sa.case((resolved, pending), else_=sa.false()).label("follow_up_pending")
    ).select_from(
        source.outerjoin(runs, runs.c.root_call_id == source.c.root_id)
        .outerjoin(jobs, jobs.c.id == source.c.root_id)
        .outerjoin(pending_outbox, pending_outbox.c.request_id == source.c.wire_id)
    )
    rows = (await session.execute(statement)).mappings().all()
    return [
        IntegrationRequestSnapshot(
            id=row["wire_id"],
            entry_ids=tuple(item["entry_id"] for item in row["entries"]),
            action_entry_id=row["action_entry_id"],
            flow_started=row["action_flow_id"] is not None,
            dismissed=row["dismissed_at"] is not None,
            resolved=row["resolved_at"] is not None,
            follow_up_pending=row["follow_up_pending"],
            root_call_id=row["root_id"],
        )
        for row in rows
    ]
