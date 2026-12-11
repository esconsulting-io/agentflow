"""Certify completed ordinary tool joins; never infer safety from an absent result."""

from typing import TYPE_CHECKING
from uuid import uuid4

from pydantic import BaseModel, ConfigDict
import sqlalchemy as sa
from sqlalchemy.orm import aliased

from config.settings import settings
from framework.batch.job_store import JobMetadata, create_job_in_session, current_job_claim
from framework.cancellation import owned_call_cancellation_outcome
from framework.context.tool_context import get_auth_principal
from framework.database.connection import tenant_write_scope
from framework.database.migration_models import ConversationPart, ForegroundContinuation
from framework.execution.root_turn_authority import current_root_turn
from framework.execution.runtime_context import RuntimeContext
from framework.execution.runtime_scope_snapshot import RuntimeScopeSnapshot
from framework.execution.scoped_runtime import capture_current_runtime_model_policy_overlay
from framework.models.executable import ExecutionContext
from framework.services.execution_contract import build_execution_part_id, build_execution_response_part_id
from framework.services.foreground_approvals import AgentApprovalContinuation, ForegroundApprovalProcessor
from framework.services.response_write_fences import WriterIntentTarget, capture_current_writer_in_session
from framework.tools.tool import Tool
from framework.utils.startup_slot import StartupSlot

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

OPERATION = "foreground_continuation"


def foreground_catalog_is_resumable(agent, selected_tools: list[str]) -> bool:
    """A recovered human principal has installation proxy authority, never a saved bearer."""
    pending = [(agent, selected_tools)]
    visited = set()
    while pending:
        current, selected = pending.pop()
        if current.config.id in visited:
            continue
        visited.add(current.config.id)
        if any(
            isinstance(tool, Tool) and tool.auth == "user"
            for tool in current.tool_manager.get_filtered_tools(selected, format="objects")
        ):
            return False
        pending.extend(
            (child, child.tool_manager.list_tools(format="names"))
            for name, child in current.sub_agents.items()
            if name in selected
        )
    return True


class ForegroundContinuationData(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    cursor: AgentApprovalContinuation
    message_id: str
    persist_trace_phases: bool
    user_email: str | None
    user_display_name: str | None


def foreground_join_is_eligible(context: ExecutionContext, request: RuntimeContext | None) -> bool:
    principal, lease, claim = get_auth_principal(), current_root_turn(), current_job_claim()
    return (
        settings.AGENTFLOW_FOREGROUND_STEP_RECOVERY_ENABLED
        and request is not None
        and context.parent_call_id is None
        and context.message_id is not None
        and lease is not None
        and lease.run_id is not None
        and lease.root_call_id == context.call_id
        and (claim is None or claim.operation == OPERATION)
        and principal is not None
        and principal.identity.kind == "human"
        and principal.runtime_budget_context is not None
        and not request.automated
        and request.tool_effects_mode == "live"
        and request.eval_environment is None
        and request.skill_preview is None
    )


async def save_foreground_join(
    context: ExecutionContext,
    cursor: AgentApprovalContinuation,
    tool_call_ids: set[str],
    *,
    resumable_catalog: bool,
    session: "AsyncSession | None" = None,
) -> None:
    """A single bounded query proves every branch has a canonical terminal response."""
    lease, principal = current_root_turn(), get_auth_principal()
    if (
        lease is None
        or lease.run_id is None
        or principal is None
        or context.message_id is None
        or context.conversation_id is None
        or principal.runtime_budget_context is None
    ):
        raise PermissionError("Foreground join requires its exact live root")
    part_ids = {build_execution_part_id(context.conversation_id, call_id) for call_id in tool_call_ids}
    response_ids = {build_execution_response_part_id(part_id) for part_id in part_ids}
    async with tenant_write_scope(session) as write_session:
        writer = await capture_current_writer_in_session(
            write_session,
            WriterIntentTarget(kind="scope", conversation_id=context.conversation_id, call_id=context.call_id),
        )
        if not resumable_catalog:
            await write_session.execute(
                sa.text("""
                UPDATE conversation_runs SET extra_metadata=jsonb_set(
                    extra_metadata, '{foreground_recovery}',
                    '{"status":"unavailable","reason":"credential_capability"}'::jsonb)
                WHERE id=:id
                """),
                {"id": lease.run_id},
            )
            return
        unjoined = aliased(ConversationPart)
        has_unjoined_branch = sa.exists(
            sa.select(unjoined.id).where(
                unjoined.conversation_id == context.conversation_id,
                unjoined.root_call_id == context.call_id,
                unjoined.part_type.in_({"tool_request", "sub_agent_request"}),
                unjoined.replaced_at.is_(None),
                sa.or_(unjoined.status.is_(None), unjoined.status.not_in({"completed", "failed", "cancelled"})),
            )
        )
        rows = (
            await write_session.execute(
                sa.select(ConversationPart.id, ConversationPart.status, has_unjoined_branch.label("unjoined")).where(
                    ConversationPart.conversation_id == context.conversation_id,
                    ConversationPart.id.in_(part_ids | response_ids),
                    ConversationPart.root_call_id == context.call_id,
                    ConversationPart.replaced_at.is_(None),
                )
            )
        ).all()
        present = {row.id: row.status for row in rows}
        if (
            not tool_call_ids
            or any(row.unjoined for row in rows)
            or not response_ids.issubset(present)
            or any(present.get(part_id) not in {"completed", "failed", "cancelled"} for part_id in part_ids)
        ):
            return  # A background/unapplied branch is not a recoverable completed join.
        saved = await write_session.get(ForegroundContinuation, lease.run_id, with_for_update=True)
        generations = saved.generations if saved is not None else [lease.authority.generation]
        if len(generations) >= 4:
            return  # Retain the finite recovery budget instead of inventing indefinite retries.
        job_id = OPERATION + "_" + uuid4().hex
        await create_job_in_session(
            write_session,
            job_id=job_id,
            user_id=principal.user_id,
            items=[],
            metadata=JobMetadata(
                operation=OPERATION,
                idempotency_key=job_id,
                budget_context=principal.runtime_budget_context.model_dump(mode="json", by_alias=True),
                model_policy_overlay=capture_current_runtime_model_policy_overlay(),
                runtime_scope_snapshot=RuntimeScopeSnapshot.capture(principal),
                config={
                    "run_id": lease.run_id,
                    "conversation_id": context.conversation_id,
                    "root_call_id": context.call_id,
                    "stale_recovery_policy": "retry",
                },
            ),
        )
        values = {
            "job_id": job_id,
            "checkpoint": ForegroundContinuationData(
                cursor=cursor,
                message_id=context.message_id,
                persist_trace_phases=context.persist_trace_phases,
                user_email=principal.email,
                user_display_name=principal.name,
            ).model_dump(mode="json"),
            "issuer": writer.root_payload(),
            "phase": "joined",
            "generations": generations,
        }
        if saved is None:
            write_session.add(ForegroundContinuation(run_id=lease.run_id, **values))
        else:
            for key, value in values.items():
                setattr(saved, key, value)


async def begin_foreground_model_dispatch(context: ExecutionContext, *, session: "AsyncSession | None" = None) -> None:
    """Invalidate an earlier safe join before any next-turn preparation can dispatch.

    A caller that passes ``session`` joins its open transaction and must commit before it dispatches.
    """
    lease = current_root_turn()
    if context.parent_call_id is not None or lease is None or lease.run_id is None:
        return
    async with tenant_write_scope(session) as write_session:
        writer = await capture_current_writer_in_session(
            write_session,
            WriterIntentTarget(kind="scope", conversation_id=context.conversation_id, call_id=context.call_id),
        )
        saved = await write_session.get(ForegroundContinuation, lease.run_id, with_for_update=True)
        if saved is not None:
            if saved.issuer != writer.root_payload():
                raise PermissionError("Foreground continuation writer was replaced")
            saved.phase = "model_dispatching"


async def preserve_interrupted_foreground_join(
    context: ExecutionContext, *, session: "AsyncSession | None" = None
) -> bool:
    """Cooperative system interruption may retain a join; an explicit Stop never does.

    A caller that passes ``session`` joins its open transaction; the lease expiry takes
    effect only when that caller commits.
    """
    lease, principal = current_root_turn(), get_auth_principal()
    if (
        not settings.AGENTFLOW_FOREGROUND_STEP_RECOVERY_ENABLED
        or context.parent_call_id is not None
        or lease is None
        or lease.run_id is None
        or principal is None
        or lease.root_call_id != context.call_id
        or (context.cancellation_token is not None and context.cancellation_token.is_set())
    ):
        return False
    if (
        await owned_call_cancellation_outcome(context.call_id, tenant=principal.tenant_name, user_id=principal.user_id)
        is not None
    ):
        return False
    async with tenant_write_scope(session) as write_session:
        writer = await capture_current_writer_in_session(
            write_session,
            WriterIntentTarget(kind="scope", conversation_id=context.conversation_id, call_id=context.call_id),
        )
        saved = await write_session.get(ForegroundContinuation, lease.run_id, with_for_update=True)
        if saved is None or saved.phase != "joined" or saved.issuer != writer.root_payload():
            return False
        # capture_current_writer locked and verified the exact live lease in this transaction.
        await write_session.execute(
            sa.text("UPDATE conversation_root_turn_leases SET expires_at=clock_timestamp() WHERE conversation_id=:id"),
            {"id": context.conversation_id},
        )
    lease.preserved_for_recovery = True
    return True


foreground_continuation_processor_slot: StartupSlot[ForegroundApprovalProcessor] = StartupSlot(
    missing="Foreground continuation requires its app runtime registration"
)


def register_foreground_continuation_processor(processor: ForegroundApprovalProcessor) -> None:
    foreground_continuation_processor_slot.set(processor)


def foreground_continuation_processor() -> ForegroundApprovalProcessor:
    return foreground_continuation_processor_slot.get()
