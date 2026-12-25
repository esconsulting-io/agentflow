"""Authenticated action binding and atomic integration-connected follow-ups."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from typing import Any, Literal
from xml.sax.saxutils import escape

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core import cancellation
from agentflow_core.chat_runs import agent_chat_runtime
from agentflow_core.chat_runs.agent_chat_runtime import start_conversation_run
from agentflow_core.context import tool_context
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversations.access_control_service import require_conversation_access
from agentflow_core.conversations.system_events import write_system_event_in_session
from agentflow_core.database import connection
from agentflow_core.database.base import CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES
from agentflow_core.database.connection import get_database
from agentflow_core.database.conversation_stream_notifications import notify_conversation_stream_changed
from agentflow_core.database.migration_models import (
    BatchJob,
    ConversationPart,
    ConversationRun,
    PersistenceOutbox,
    visible_root_message_sql,
)
from agentflow_core.database.outbox_contract import HANDLER_INTEGRATION_CONNECTED_FOLLOW_UP
from agentflow_core.execution.runtime_budget_snapshot import require_runtime_budget_context
from agentflow_core.execution.runtime_scope_snapshot import require_runtime_scope_snapshot
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.integrations.action_requests import action_request_id, parse_action_request_id
from agentflow_core.integrations.failure_ledger import record_integration_success
from agentflow_core.integrations.integration_follow_up_tasks import stop_local_integration_follow_up
from agentflow_core.integrations.states import UnknownIntegrationEntry, resolve_integration_states
from agentflow_core.models.system_events import SystemEventKind
from agentflow_core.outbox_service import enqueue_outbox_in_session
from agentflow_core.provider_catalog.directory import get_integration_directory
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.utils.db_session import write_scope

INTEGRATION_CONNECTED_FOLLOW_UP_OPERATION = "integration_connected_follow_up"


class IntegrationActionConflict(ValueError):
    """The requested action is no longer available on this owned card."""


class IntegrationActionNotFound(LookupError):
    """An action request is absent or belongs to another member."""


@dataclass(frozen=True, slots=True)
class IntegrationActionCompletion:
    status: Literal["continuing", "resolved", "already_resolved", "connecting"]
    conversation_id: str
    root_call_id: str | None = None


def integration_follow_up_call_id(request_id: str) -> str:
    digest = hashlib.sha256(request_id.encode()).hexdigest()[:32]
    return f"integration_follow_up_{digest}"


def integration_follow_up_seed_id(request_id: str) -> str:
    digest = hashlib.sha256(request_id.encode()).hexdigest()[:32]
    return f"msg_integration_connected_{digest}"


async def _owned_request(session: AsyncSession, request_id: str, principal: AuthenticatedPrincipal) -> Any:
    if principal.principal_kind != "human" or principal.is_runtime_session:
        raise PermissionError("Integration actions require a signed-in member")
    row = (
        await session.execute(
            sa.text("SELECT * FROM integration_action_requests WHERE id = :id AND user_id = :user_id FOR UPDATE"),
            {"id": parse_action_request_id(request_id), "user_id": principal.user_id},
        )
    ).first()
    if row is None:
        raise IntegrationActionNotFound("Integration action request was not found")
    await require_conversation_access(
        row.conversation_id, principal.user_id, required_access_level="editor", session=session
    )
    return row


def _require_offered_entry(row: Any, entry_id: str) -> None:
    if not any(entry["entry_id"] == entry_id for entry in row.entries):
        raise IntegrationActionConflict("Integration was not offered by this action request")


async def validate_integration_action_in_session(
    session: AsyncSession,
    *,
    request_id: str,
    entry_id: str,
    principal: AuthenticatedPrincipal,
    expected_agent_id: str,
) -> None:
    """Fence an add-to-agent mutation to the pending, owned card it came from."""
    row = await _owned_request(session, request_id, principal)
    if row.agent_id != expected_agent_id:
        raise IntegrationActionConflict("Integration action belongs to another agent")
    _require_offered_entry(row, entry_id)
    if row.dismissed_at is not None:
        raise IntegrationActionConflict("Integration action request was dismissed")


def integration_follow_up_pending_clause(
    *,
    conversation_id,
    original_user_seq,
    root_call_id,
    request_id,
    run_exists=None,
    run_active=None,
    job_active=None,
    outbox_active=None,
):
    """One predicate for completion responses and bulk history hydration, including queued/outbox-only roots."""

    newer = ConversationPart.__table__.alias("integration_newer")
    run = ConversationRun.__table__.alias("integration_run")
    job = BatchJob.__table__.alias("integration_job")
    outbox = PersistenceOutbox.__table__.alias("integration_outbox")

    def exists(table, *conditions):
        return sa.exists(sa.select(1).select_from(table).where(*conditions).correlate_except(table))

    if run_exists is None:
        run_exists = exists(run, run.c.root_call_id == root_call_id)
    if run_active is None:
        run_active = exists(
            run, run.c.root_call_id == root_call_id, run.c.status.in_(CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES)
        )
    if job_active is None:
        job_active = exists(
            job,
            job.c.id == root_call_id,
            job.c.status.not_in(("completed", "failed", "cancelled", "submission_unknown")),
        )
    if outbox_active is None:
        outbox_active = exists(
            outbox,
            outbox.c.handler == HANDLER_INTEGRATION_CONNECTED_FOLLOW_UP,
            outbox.c.payload["request_id"].astext == request_id,
            outbox.c.next_retry_at < sa.literal_column("'infinity'::timestamptz"),
        )
    return sa.and_(
        ~exists(
            newer,
            newer.c.conversation_id == conversation_id,
            newer.c.part_type == "user",
            newer.c.seq > original_user_seq,
            sa.text(visible_root_message_sql("integration_newer")),
        ),
        sa.case((run_exists, run_active), else_=sa.or_(job_active, outbox_active)),
    )


async def _resolved_completion(session: AsyncSession, row: Any) -> IntegrationActionCompletion:
    """A duplicate completion retains Stop only while its durable follow-up is live."""
    root_id = integration_follow_up_call_id(action_request_id(row.id))
    pending = False
    if row.dismissed_at is None:
        pending = bool(
            await session.scalar(
                sa.select(
                    integration_follow_up_pending_clause(
                        conversation_id=sa.literal(row.conversation_id),
                        original_user_seq=sa.literal(row.original_user_seq),
                        root_call_id=sa.literal(root_id),
                        request_id=sa.literal(action_request_id(row.id)),
                    )
                )
            )
        )
    return IntegrationActionCompletion("already_resolved", row.conversation_id, root_id if pending else None)


async def bind_integration_action_flow(
    *,
    request_id: str,
    entry_id: str | None = None,
    flow_id: str,
    principal: AuthenticatedPrincipal,
    server_id: str | None = None,
    provider_id: str | None = None,
    session: AsyncSession | None = None,
) -> None:
    """Bind a provider flow before its authorization URL is returned to the member."""
    async with write_scope(await get_database(), session) as scoped:
        row = await _owned_request(scoped, request_id, principal)
        if row.resolved_at is not None or row.dismissed_at is not None:
            raise IntegrationActionConflict("Integration action request is no longer pending")
        offered = {item["entry_id"] for item in row.entries}
        candidates = [
            entry
            for entry in await get_integration_directory(scoped, include_installed_alternatives=True)
            if entry.entry_id in offered
            and entry.server_id == server_id
            and entry.provider_id == provider_id
            and (entry_id is None or entry.entry_id == entry_id)
        ]
        if len(candidates) != 1:
            raise IntegrationActionConflict("OAuth flow does not match one offered integration")
        entry_id = candidates[0].entry_id
        states = await resolve_integration_states(
            scoped, principal=principal, agent_id=row.agent_id, entry_ids=[entry_id]
        )
        if not any(action.kind in {"connect", "reconnect", "grant_access"} for action in states[0].actions):
            raise IntegrationActionConflict("This integration action does not authorize an OAuth connection")
        await scoped.execute(
            sa.text(
                "UPDATE integration_action_requests SET action_started_at = :now, action_entry_id = :entry_id, "
                "action_flow_id = :flow_id, credential_grant_id = NULL, connection_id = NULL WHERE id = :id"
            ),
            {"id": row.id, "now": utc_now_aware(), "entry_id": entry_id, "flow_id": flow_id},
        )


async def _resolve_request_in_session(
    session: AsyncSession,
    row: Any,
    *,
    entry_id: str,
    display_name: str,
    account_label: str | None,
    ready_entry: dict[str, Any],
) -> IntegrationActionCompletion:
    """Resolve once; event, visible run and durable outbox share the caller transaction."""
    wire_id = action_request_id(row.id)
    if row.resolved_at is not None:
        return await _resolved_completion(session, row)
    if row.dismissed_at is not None:
        raise IntegrationActionConflict("Integration action request was dismissed")
    _require_offered_entry(row, entry_id)
    newer_user = bool(
        await session.scalar(
            sa.text(
                "SELECT EXISTS (SELECT 1 FROM conversation_parts part "  # noqa: S608  # QRY-5[sql-builder]: visible_root_message_sql('part') returns a fixed predicate for a literal alias
                "WHERE part.conversation_id = :conversation_id AND part.part_type = 'user' "
                f"AND part.seq > :seq AND {visible_root_message_sql('part')})"
            ),
            {"conversation_id": row.conversation_id, "seq": row.original_user_seq},
        )
    )
    part_id = f"ctx_integration_connected_{row.id}"
    body = f"User connected {escape(display_name)}"
    if account_label is not None:
        body += f" ({escape(account_label)})"
    body += (
        ". Its tools are now available. Finish the user's earlier request. "
        "Before retrying any earlier write whose outcome was uncertain, verify whether it completed."
    )
    await write_system_event_in_session(
        session,
        conversation_id=row.conversation_id,
        part_id=part_id,
        kind=SystemEventKind.INTEGRATION_CONNECTED,
        trigger_display="Integration connected",
        body=body,
        attrs={"entry_id": entry_id},
        metadata={
            "integration_action_request_id": wire_id,
            "entry_id": entry_id,
            "display_name": display_name,
            **({"account_label": account_label} if account_label is not None else {}),
        },
    )
    await session.execute(
        sa.text(
            "UPDATE integration_action_requests SET resolved_at = :now, resolved_entry_id = :entry_id, "
            "connected_part_id = :part_id, entries = CAST(:entries AS jsonb) WHERE id = :id"
        ),
        {
            "id": row.id,
            "now": utc_now_aware(),
            "entry_id": entry_id,
            "part_id": part_id,
            "entries": json.dumps([ready_entry if item["entry_id"] == entry_id else item for item in row.entries]),
        },
    )
    if newer_user:
        return IntegrationActionCompletion("resolved", row.conversation_id)
    root_id = integration_follow_up_call_id(wire_id)
    active = await session.scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM conversation_runs WHERE conversation_id = :conversation_id "
            "AND status = ANY(CAST(:statuses AS VARCHAR(50)[])))"
        ),
        {"conversation_id": row.conversation_id, "statuses": sorted(CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES)},
    )
    if not active:
        agent_id = await session.scalar(
            sa.text("SELECT agent_id FROM conversations WHERE id = :id"), {"id": row.conversation_id}
        )
        if not isinstance(agent_id, str) or not agent_id:
            raise IntegrationActionConflict("Conversation has no agent to resume")
        await start_conversation_run(
            conversation_id=row.conversation_id,
            message_id=integration_follow_up_seed_id(wire_id),
            root_call_id=root_id,
            user_id=row.user_id,
            agent_id=agent_id,
            stream=False,
            origin_type=INTEGRATION_CONNECTED_FOLLOW_UP_OPERATION,
            execution_kind="foreground",
            session=session,
        )
    payload = {
        **row.action_context,
        "conversation_id": row.conversation_id,
        "user_id": row.user_id,
        "request_id": wire_id,
    }
    await enqueue_outbox_in_session(session, HANDLER_INTEGRATION_CONNECTED_FOLLOW_UP, payload)
    return IntegrationActionCompletion("continuing", row.conversation_id, root_id)


async def complete_integration_action_in_session(
    session: AsyncSession,
    *,
    request_id: str,
    entry_id: str,
    principal: AuthenticatedPrincipal,
    expected_agent_id: str | None = None,
) -> IntegrationActionCompletion:
    """Readiness-check and resolve a card inside an explicit add-to-agent transaction."""
    row = await _owned_request(session, request_id, principal)
    if expected_agent_id is not None and row.agent_id != expected_agent_id:
        raise IntegrationActionConflict("Integration action belongs to another agent")
    _require_offered_entry(row, entry_id)
    if row.resolved_at is not None:
        return await _resolved_completion(session, row)
    try:
        states = await resolve_integration_states(
            session, principal=principal, agent_id=row.agent_id, entry_ids=[entry_id]
        )
    except (UnknownIntegrationEntry, LookupError) as exc:
        raise IntegrationActionConflict("Integration is no longer available for this agent") from exc
    state = states[0]
    if state.state == "connecting":
        return IntegrationActionCompletion("connecting", row.conversation_id)
    if state.state != "ready":
        raise IntegrationActionConflict("Integration is not ready for this agent")
    return await _resolve_request_in_session(
        session,
        row,
        entry_id=entry_id,
        display_name=state.display_name,
        account_label=state.account_label,
        ready_entry=state.to_wire(),
    )


async def complete_integration_action(
    *, request_id: str, entry_id: str, principal: AuthenticatedPrincipal
) -> IntegrationActionCompletion:
    # Boundary: the stream notification follows the commit; a caller in a transaction uses the _in_session form.
    async with write_scope(await get_database(), None) as session:
        completion = await complete_integration_action_in_session(
            session, request_id=request_id, entry_id=entry_id, principal=principal
        )
    await notify_conversation_stream_changed(completion.conversation_id)
    return completion


async def complete_bound_oauth_action_in_session(
    session: AsyncSession,
    *,
    flow_id: str,
    user_id: str,
    connection_id: str | None = None,
    credential_grant_id: str | None = None,
) -> None:
    """Resolve only a card explicitly bound to the successful provider flow/grant."""
    row = (
        await session.execute(
            sa.text(
                "SELECT * FROM integration_action_requests WHERE action_flow_id = :flow_id AND user_id = :user_id "
                "AND resolved_at IS NULL AND dismissed_at IS NULL FOR UPDATE"
            ),
            {"flow_id": flow_id, "user_id": user_id},
        )
    ).first()
    if row is None:
        return
    if row.action_entry_id is None:
        raise IntegrationActionConflict("OAuth action has no bound integration")
    await session.execute(
        sa.text(
            "UPDATE integration_action_requests SET connection_id = :connection_id, "
            "credential_grant_id = CAST(:grant_id AS uuid) WHERE id = :id"
        ),
        {"id": row.id, "connection_id": connection_id, "grant_id": credential_grant_id},
    )

    tenant = connection.get_current_tenant()
    if not tenant:
        raise IntegrationActionConflict("Integration completion requires tenant context")
    principal = tool_context.build_internal_proxy_principal(
        tenant_id=tenant,
        user_id=row.user_id,
        runtime_budget_context=require_runtime_budget_context(row.action_context, owner="integration OAuth completion"),
        runtime_scope_snapshot=require_runtime_scope_snapshot(row.action_context, owner="integration OAuth completion"),
    )
    try:
        states = await resolve_integration_states(
            session, principal=principal, agent_id=row.agent_id, entry_ids=[row.action_entry_id]
        )
    except (UnknownIntegrationEntry, LookupError, PermissionError):
        # The member still owns the newly connected account; lost agent access only suppresses the follow-up.
        return
    state = states[0]
    if state.state != "ready":
        return
    await _resolve_request_in_session(
        session,
        row,
        entry_id=row.action_entry_id,
        display_name=state.display_name,
        account_label=state.account_label,
        ready_entry=state.to_wire(),
    )


async def stop_integration_action(*, request_id: str, principal: AuthenticatedPrincipal) -> None:
    # Boundary: the dismissal commits before cancellation is delivered below.
    async with write_scope(await get_database(), None) as session:
        row = await _owned_request(session, request_id, principal)
        await session.execute(
            sa.text("UPDATE integration_action_requests SET dismissed_at = :now WHERE id = :id"),
            {"id": row.id, "now": utc_now_aware()},
        )

    stop_local_integration_follow_up(request_id)
    root_id = integration_follow_up_call_id(request_id)
    run = await ConversationService.get_run_by_root_call_id(root_id)
    if (
        run is None or run.status in CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES
    ) and not await cancellation.deliver_call_cancellation(
        root_id, tenant=principal.tenant_name, user_id=principal.user_id
    ):
        raise IntegrationActionConflict("Stop is recorded but cancellation delivery is temporarily unavailable")
    if run is not None and run.status in CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES:
        await agent_chat_runtime.settle_conversation_run(run_id=run.id, status="cancelled")


async def complete_connection_action(
    session: AsyncSession, *, user_id: str, provider_id: str, flow_id: str, connection_id: str
) -> None:
    """Record successful authentication before settling the bound action."""
    await record_integration_success(
        session, user_id=user_id, entry_id=f"connection:{provider_id}", auth_succeeded=True
    )
    await complete_bound_oauth_action_in_session(session, flow_id=flow_id, user_id=user_id, connection_id=connection_id)
