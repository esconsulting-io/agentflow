"""Opt-in, reference-based approval handoff for one foreground tool wait."""

from collections.abc import AsyncGenerator, Awaitable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator
import sqlalchemy as sa
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from config.settings import settings
from framework.artifacts.json_contract import canonical_json_hash, json_values_equal
from framework.batch.job_store import (
    BatchJobOwnership,
    JobMetadata,
    create_job_in_session,
    current_job_claim,
    lock_processing_claim_in_session,
)
from framework.context.tool_context import bind_tool_runtime_scopes, get_auth_principal
from framework.database.connection import tenant_session_scope, tenant_write_scope
from framework.database.migration_models import (
    ApprovalDispatchWait,
    BatchJob,
    ConversationRun,
    ForegroundApprovalCheckpoint,
    ForegroundContinuation,
)
from framework.database.queue_claim import skip_locked_select
from framework.exceptions import ToolExecutionError
from framework.execution.approval_dispatch import ApprovalDispatchParked
from framework.execution.root_turn_authority import RootTurnLease, current_root_turn
from framework.execution.runtime_context import RuntimeContext
from framework.execution.runtime_scope_snapshot import RuntimeScopeSnapshot
from framework.execution.scoped_runtime import capture_current_runtime_model_policy_overlay
from framework.models.approval_models import ApprovalRequest
from framework.models.executable import Event, ExecutionContext
from framework.models.saved_agent_definition import SavedAgentDefinition
from framework.services.approval_manager import (
    DurableDispatchApproval,
    dispatch_request_payload,
    ensure_dispatch_approval_card,
    queue_resolved_dispatch_waits,
)
from framework.services.chat_event_fields import event_call_ids, event_metadata, event_type_value
from framework.services.foreground_steps import ForegroundStepRecovery
from framework.services.response_write_fences import (
    RUN_WRITER_KEY,
    WriterIntentTarget,
    WriterIssuer,
    capture_current_writer_in_session,
    park_root_writer_for_approval_in_session,
)
from framework.streaming.conversation_stream_notifications import notify_conversation_streams_changed
from framework.tools.runtime_context import ToolRuntimeContext, ToolRuntimeSnapshot
from framework.utils.json_types import JsonObject
from framework.utils.startup_slot import StartupSlot

if TYPE_CHECKING:
    from framework.tools.tool_manager import ToolManager

FOREGROUND_APPROVAL_OPERATION = "foreground_approval"


class AgentApprovalInvocation(BaseModel):
    """An accepted frame, not permission to enter its delegated call again."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    definition: SavedAgentDefinition
    call_id: str = Field(min_length=1)
    parent_call_id: str | None
    depth: int = Field(ge=0)
    input_seq: int = Field(ge=0)
    tool_fingerprints: dict[str, str]
    tool_assignment_owners: dict[str, str]
    sub_agent_ids: dict[str, str]
    sub_agent_fingerprints: dict[str, str]


class AgentApprovalContinuation(BaseModel):
    """Accepted orchestration policy; transcript content stays in conversation parts."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    request_context: dict[str, Any]
    parameters: dict[str, Any]
    turn_budget: dict[str, int | bool]
    selected_tools: list[str]
    user_message_seq: int
    invocation: AgentApprovalInvocation
    parent: "AgentApprovalContinuation | None" = None

    @model_validator(mode="after")
    def validate_accepted_policy(self):
        from framework.agents._models import (  # noqa: PLC0415  # LAYER-1: cycle with _models
            LLM_CALL_OVERRIDES_ADAPTER,
            _RunState,
        )

        _RunState.parse_turn_budget_checkpoint(self.turn_budget)
        parameters = LLM_CALL_OVERRIDES_ADAPTER.validate_python(self.parameters)
        if not isinstance(parameters.model, str) or not parameters.model:
            raise ValueError("An approval continuation requires its accepted effective model")
        context = RuntimeContext.from_payload(self.request_context)
        if context.automated or context.tool_effects_mode != "live" or context.eval_environment is not None:
            raise ValueError("An approval continuation requires an ordinary live human run")
        known = self.invocation.tool_fingerprints.keys() | self.invocation.sub_agent_ids.keys()
        if not set(self.selected_tools).issubset(known):
            raise ValueError("An approval frame requires every selected capability's accepted authority")
        if set(self.invocation.sub_agent_ids.values()) != self.invocation.sub_agent_fingerprints.keys():
            raise ValueError("An approval frame requires its exact selected child relationships")
        if self.invocation.tool_assignment_owners.keys() != self.invocation.tool_fingerprints.keys():
            raise ValueError("An approval frame requires every tool's exact assignment owner")
        owners = {self.invocation.definition.agent_id}
        calls = {self.invocation.call_id}
        ancestor = self.parent
        while ancestor is not None:
            if ancestor.invocation.call_id in calls:
                raise ValueError("An approval frame cannot repeat an invocation")
            calls.add(ancestor.invocation.call_id)
            owners.add(ancestor.invocation.definition.agent_id)
            ancestor = ancestor.parent
        if not set(self.invocation.tool_assignment_owners.values()).issubset(owners):
            raise ValueError("An approval frame's tools require their accepted self or ancestor owner")
        if self.parent is not None:
            if (
                self.invocation.parent_call_id != self.parent.invocation.call_id
                or self.invocation.depth != self.parent.invocation.depth + 1
                or self.user_message_seq != self.parent.user_message_seq
                or self.invocation.definition.agent_id not in self.parent.invocation.sub_agent_ids.values()
            ):
                raise ValueError("An approval frame requires its exact accepted parent")
        elif (
            self.invocation.parent_call_id is not None
            or self.invocation.depth != 0
            or self.invocation.input_seq != self.user_message_seq
        ):
            raise ValueError("A delegated approval frame requires its accepted parent")
        return self


class ForegroundApprovalCheckpointData(BaseModel):
    """Arguments/results remain in their authorized execution part and approval record."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    version: int = Field(default=1, ge=1, le=1)
    kind: Literal["direct_tool", "agent_tool"] = "direct_tool"
    agent_continuation: AgentApprovalContinuation | None = None
    source_continuation_job_id: str | None = None
    agent_id: str = Field(min_length=1)
    tool_assignment_agent_id: str = Field(min_length=1)
    request_part_id: str = Field(min_length=1)
    message_id: str | None
    tool_policy_fingerprints: dict[str, str]
    tool_runtime: dict[str, Any]
    user_email: str | None
    user_display_name: str | None
    persist_trace_phases: bool

    @model_validator(mode="after")
    def validate_continuation_kind(self):
        if (self.kind == "agent_tool") != (self.agent_continuation is not None):
            raise ValueError("Agent approval checkpoints require their exact continuation cursor")
        return self


@dataclass(frozen=True)
class ForegroundToolApprovalScope:
    agent_id: str
    tool_assignment_agent_id: str
    tool_name: str
    request_part_id: str
    request_context: RuntimeContext
    runtime: ToolRuntimeContext
    fingerprints: dict[str, str]
    persist_trace_phases: bool
    agent_continuation: AgentApprovalContinuation | None = None


_agent_continuation: ContextVar[AgentApprovalContinuation | None] = ContextVar("foreground_agent_cursor", default=None)
_resumed_budget: ContextVar[tuple[str, AgentApprovalContinuation] | None] = ContextVar(
    "foreground_agent_resume_budget", default=None
)


_scope: ContextVar[ForegroundToolApprovalScope | None] = ContextVar("foreground_tool_approval", default=None)


def foreground_approval_context_is_eligible(request_context: RuntimeContext) -> bool:
    principal = get_auth_principal()
    claim, lease, budget = current_job_claim(), current_root_turn(), _resumed_budget.get()
    continuation = (
        claim is not None
        and (
            claim.operation == "foreground_continuation"
            or (
                claim.operation == FOREGROUND_APPROVAL_OPERATION
                and settings.AGENTFLOW_FOREGROUND_APPROVAL_SUCCESSORS_ENABLED
            )
        )
        and settings.AGENTFLOW_FOREGROUND_STEP_RECOVERY_ENABLED
        and budget is not None
        and lease is not None
        and budget[0] == lease.root_call_id
    )
    return (
        settings.AGENTFLOW_DURABLE_FOREGROUND_APPROVALS_ENABLED
        and (claim is None or continuation)
        and request_context.skill_preview is None
        and request_context.eval_environment is None
        and not request_context.automated
        and request_context.tool_effects_mode == "live"
        and principal is not None
        and principal.identity.kind == "human"
        and principal.runtime_budget_context is not None
    )


def require_selected_foreground_approval_tools(
    manager: "ToolManager",
    selected_tools: list[str] | None,
    request_context: RuntimeContext,
    *,
    call_id: str,
) -> None:
    """Reject a known impossible explicit selection before any model or prompt-preparation call."""
    if selected_tools is None or not foreground_approval_context_is_eligible(request_context):
        return
    from framework.tools.tool import Tool  # noqa: PLC0415  # LAYER-1: cycle, framework.tools.tool imports this module

    with bind_tool_runtime_scopes(
        knowledge_bases=request_context.knowledge_bases,
        knowledge_base_scope=request_context.knowledge_base_scope,
        skills=request_context.skills,
        artifacts=request_context.artifacts,
        tool_approval_policies=request_context.tool_approval_policies,
        goal_mode_active=request_context.goal_mode_active,
    ):
        for name in selected_tools:
            tool = manager.get_tool(name)
            if not isinstance(tool, Tool):
                continue
            policy = tool._effective_approval_config(manager.get_effective_approval_config(tool.name))
            if policy is not None and policy.enabled and (tool.auth == "user" or policy.escalate_on_timeout):
                raise ToolExecutionError(
                    message=f"The selected tool '{tool.name}' cannot safely pause for approval in this execution mode.",
                    tool_name=tool.name,
                    inputs={},
                    execution_id=call_id,
                    is_retryable=False,
                    error_type="DURABLE_APPROVAL_UNSUPPORTED",
                )


def foreground_tool_approval_scope(
    *,
    agent_id: str,
    tool_assignment_agent_id: str,
    tool: Any,
    request_part_id: str,
    request_context: RuntimeContext,
    runtime: ToolRuntimeContext,
    fingerprints: dict[str, str] | None,
    persist_trace_phases: bool,
) -> ForegroundToolApprovalScope | None:
    """Unsupported authority remains live; a preview can never become queued capability."""
    if (
        not foreground_approval_context_is_eligible(request_context)
        or tool.auth == "user"
        or fingerprints is None
        or tool.name not in fingerprints
    ):
        return None
    return ForegroundToolApprovalScope(
        agent_id,
        tool_assignment_agent_id,
        tool.name,
        request_part_id,
        request_context,
        runtime,
        dict(fingerprints),
        persist_trace_phases,
        _agent_continuation.get(),
    )


@contextmanager
def _bind_scope(scope: ForegroundToolApprovalScope) -> Iterator[None]:
    token = _scope.set(scope)
    try:
        yield
    finally:
        _scope.reset(token)


def _require_accepted_agent_frame(
    scope: ForegroundToolApprovalScope, continuation: AgentApprovalContinuation, lease: RootTurnLease | None
) -> None:
    frame = continuation.invocation
    if (
        frame.definition.agent_id != scope.agent_id
        or frame.tool_assignment_owners.get(scope.tool_name) != scope.tool_assignment_agent_id
        or frame.tool_fingerprints.get(scope.tool_name) != scope.fingerprints.get(scope.tool_name)
    ):
        raise PermissionError("Foreground approval lost its accepted executing frame")
    root = continuation
    while root.parent is not None:
        root = root.parent
    if lease is None or root.invocation.call_id != lease.root_call_id:
        raise PermissionError("Foreground approval lost its accepted root invocation")


def _foreground_checkpoint(
    scope: ForegroundToolApprovalScope,
    continuation: AgentApprovalContinuation | None,
    claim: BatchJobOwnership | None,
    context: ExecutionContext,
) -> ForegroundApprovalCheckpointData:
    return ForegroundApprovalCheckpointData(
        kind="agent_tool" if continuation is not None else "direct_tool",
        agent_continuation=continuation,
        source_continuation_job_id=(
            claim.job_id if claim is not None and claim.operation == "foreground_continuation" else None
        ),
        agent_id=scope.agent_id,
        tool_assignment_agent_id=scope.tool_assignment_agent_id,
        request_part_id=scope.request_part_id,
        message_id=context.message_id,
        tool_policy_fingerprints=scope.fingerprints,
        tool_runtime=ToolRuntimeSnapshot(
            memory_enabled=scope.runtime.memory_enabled,
            chat_search_enabled=scope.runtime.chat_search_enabled,
            memory_policy=scope.runtime.memory_policy,
            resources=scope.runtime.resources,
            client=scope.runtime.client,
            budget_context=scope.runtime.budget_context,
        ).to_payload(),
        user_email=scope.runtime.identity.user_email,
        user_display_name=scope.runtime.identity.user_display_name,
        persist_trace_phases=scope.persist_trace_phases,
    )


async def _lock_foreground_predecessor(
    session: AsyncSession,
    claim: BatchJobOwnership | None,
    *,
    run_id: str,
    issuer: WriterIssuer,
    continuation: AgentApprovalContinuation | None,
) -> tuple[ForegroundApprovalCheckpoint | None, ForegroundStepRecovery | None]:
    """Lock and verify the exact continued or approved predecessor this claim resumes, if any."""
    predecessor = None
    predecessor_step = None
    if claim is not None and claim.operation == "foreground_continuation":
        source = await session.get(ForegroundContinuation, run_id, with_for_update=True)
        if (
            source is None
            or source.job_id != claim.job_id
            or source.phase != "model_dispatching"
            or source.issuer != issuer.root_payload()
            or continuation is None
        ):
            raise PermissionError("Foreground approval has no exact continued root predecessor")
    elif claim is not None:
        predecessor = await session.get(ForegroundApprovalCheckpoint, claim.job_id, with_for_update=True)
        predecessor_step = (
            ForegroundStepRecovery.model_validate(predecessor.step_recovery)
            if predecessor is not None and predecessor.step_recovery is not None
            else None
        )
        if (
            not settings.AGENTFLOW_FOREGROUND_APPROVAL_SUCCESSORS_ENABLED
            or claim.operation != FOREGROUND_APPROVAL_OPERATION
            or continuation is None
            or predecessor is None
            or predecessor.run_id != run_id
            or predecessor.started_at is None
            or predecessor.parked_at is None
            or predecessor_step is None
            or predecessor_step.phase != "model_dispatching"
            or predecessor_step.claim_generation != claim.generation
        ):
            raise PermissionError("Foreground approval has no exact approved predecessor")
    return predecessor, predecessor_step


async def _retained_foreground_tool_request(
    session: AsyncSession,
    *,
    run_id: str,
    scope: ForegroundToolApprovalScope,
    call_id: str | None,
    parent_call_id: str | None,
) -> RowMapping | None:
    return (
        (
            await session.execute(
                sa.text("""
                SELECT run.extra_metadata
                FROM conversation_runs run JOIN conversation_parts part ON part.conversation_id=run.conversation_id
                WHERE run.id=:run_id AND part.id=:part_id AND part.call_id=:call_id
                  AND part.root_call_id=run.root_call_id AND part.parent_call_id IS NOT DISTINCT FROM :parent_call_id
                  AND part.part_type='tool_request' AND part.replaced_at IS NULL
                """),
                {
                    "run_id": run_id,
                    "part_id": scope.request_part_id,
                    "call_id": call_id,
                    "parent_call_id": parent_call_id,
                },
            )
        )
        .mappings()
        .one_or_none()
    )


async def prepare_foreground_approval(
    request: ApprovalRequest, *, context: ExecutionContext, session: AsyncSession | None = None
) -> DurableDispatchApproval | None:
    """Persist a future dispatch before exposing its card; never infer an old card is resumable.

    A caller that passes ``session`` joins its open transaction and must commit it before
    anyone acts on the returned card.
    """
    scope = _scope.get()
    if scope is None:
        return None
    lease, principal = current_root_turn(), get_auth_principal()
    continuation = scope.agent_continuation
    expected_parent = continuation.invocation.call_id if continuation is not None else None
    if continuation is not None:
        _require_accepted_agent_frame(scope, continuation, lease)
    if lease is not None and context.parent_call_id != expected_parent:
        return None
    if (
        lease is None
        or lease.run_id is None
        or principal is None
        or principal.runtime_budget_context is None
        or context.parent_call_id != expected_parent
        or (continuation is None and request.call_id != lease.root_call_id)
        or (continuation is not None and request.call_id == lease.root_call_id)
        or request.conversation_id != lease.authority.conversation_id
        or request.user_id != principal.user_id
        or request.tool_name != scope.tool_name
    ):
        raise PermissionError("Foreground approval requires its exact admitted direct tool and recipient")

    job_id = "foreground_approval_" + canonical_json_hash([lease.run_id, request.call_id])
    request.dispatch_wait_job_id = job_id
    claim = current_job_claim()
    checkpoint = _foreground_checkpoint(scope, continuation, claim, context)
    async with tenant_write_scope(session) as write_session:
        if claim is not None:
            await lock_processing_claim_in_session(write_session, claim)
        issuer = await capture_current_writer_in_session(
            write_session,
            WriterIntentTarget(
                kind="scope",
                conversation_id=request.conversation_id,
                call_id=request.call_id,
                root_call_id=lease.root_call_id,
            ),
        )
        if issuer.run_id != lease.run_id or issuer.actor_id != request.user_id:
            raise PermissionError("Foreground approval does not belong to this run")
        predecessor, predecessor_step = await _lock_foreground_predecessor(
            write_session, claim, run_id=lease.run_id, issuer=issuer, continuation=continuation
        )
        retained = await _retained_foreground_tool_request(
            write_session, run_id=lease.run_id, scope=scope, call_id=request.call_id, parent_call_id=expected_parent
        )
        if retained is None:
            raise PermissionError("Foreground approval requires its persisted tool request")
        if predecessor_step is not None and not json_values_equal(
            predecessor_step.issuer, retained["extra_metadata"][RUN_WRITER_KEY]["issuer"]
        ):
            raise PermissionError("Foreground approval predecessor does not own this root issuer")
        existing = await create_job_in_session(
            write_session,
            job_id=job_id,
            user_id=request.user_id,
            items=[],
            metadata=JobMetadata(
                operation=FOREGROUND_APPROVAL_OPERATION,
                idempotency_key=job_id,
                budget_context=principal.runtime_budget_context.model_dump(mode="json", by_alias=True),
                model_policy_overlay=capture_current_runtime_model_policy_overlay(),
                runtime_scope_snapshot=RuntimeScopeSnapshot.capture(principal),
                config={
                    "run_id": lease.run_id,
                    "agent_id": scope.agent_id,
                    "conversation_id": request.conversation_id,
                    "message_id": context.message_id,
                    "tool_call_id": request.call_id,
                    "tool_name": scope.tool_name,
                    "parent_call_id": expected_parent,
                    "root_call_id": lease.root_call_id,
                    "approval_wait_id": request.id,
                },
            ),
            run_after=datetime.max.replace(tzinfo=timezone.utc),
        )
        if existing is not None:
            raise PermissionError("This foreground approval dispatch was already admitted")
        write_session.add(
            ApprovalDispatchWait(
                job_id=job_id,
                approval_id=request.id,
                request=dispatch_request_payload(request),
                protocol="foreground_v1",
                parent_call_id=expected_parent,
                root_call_id=lease.root_call_id,
            )
        )
        await write_session.flush()
        write_session.add(
            ForegroundApprovalCheckpoint(
                job_id=job_id,
                run_id=lease.run_id,
                predecessor_job_id=predecessor.job_id if predecessor is not None else None,
                checkpoint=checkpoint.model_dump(mode="json"),
                original_writer=retained["extra_metadata"][RUN_WRITER_KEY],
            )
        )
    persisted, _response = await ensure_dispatch_approval_card(request)
    # Even an immediately resolved card hands off only after this producer drains.
    return DurableDispatchApproval(persisted, None, job_id, protocol="foreground_v1")


async def scoped_foreground_approval_events(
    events: AsyncGenerator[Event, None], scope: ForegroundToolApprovalScope
) -> AsyncGenerator[Event, None]:
    try:
        while True:
            try:
                with _bind_scope(scope):
                    event = await anext(events)
            except StopAsyncIteration:
                return
            yield event
    finally:
        with _bind_scope(scope):
            await events.aclose()


async def foreground_tool_approval_events(
    events: AsyncGenerator[Event, None], scope: ForegroundToolApprovalScope
) -> AsyncGenerator[Event, None]:
    try:
        async for event in scoped_foreground_approval_events(events, scope):
            yield event
    except ApprovalDispatchParked as parked:
        await park_foreground_approval(parked.job_id)


async def park_foreground_approval(job_id: str, *, session: AsyncSession | None = None) -> None:
    """Park the root writer, then wake an already resolved approval in its own transaction.

    A caller that passes ``session`` joins its open transaction for both writes.
    """
    async with tenant_write_scope(session) as write_session:
        approval_id = await park_root_writer_for_approval_in_session(write_session, job_id)
        await write_session.execute(
            sa.text("""
            UPDATE batch_jobs job SET run_after=COALESCE((wait.request->>'expires_at')::timestamptz,
                'infinity'::timestamptz)
            FROM approval_dispatch_waits wait WHERE job.id=:id AND wait.job_id=job.id
            """),
            {"id": job_id},
        )
    await queue_resolved_dispatch_waits(approval_id=approval_id, session=session)


def is_foreground_approval_event(event: Any) -> bool:
    call_id, parent, root = event_call_ids(event)
    return (
        event_type_value(event) == "approval_required"
        and call_id is not None
        and root is not None
        and event_metadata(event).get("approval_wait_protocol") == "foreground_v1"
    )


async def require_parked_foreground_approval(run_id: str, *, session: AsyncSession | None = None) -> None:
    """An event cannot turn an arbitrary unfinished stream into a durable wait."""
    async with tenant_session_scope(session) as read_session:
        valid = await read_session.scalar(
            sa.text("""
            SELECT EXISTS (
                SELECT 1 FROM foreground_approval_checkpoints checkpoint
                JOIN conversation_runs run ON run.id=checkpoint.run_id
                JOIN approval_dispatch_waits wait ON wait.job_id=checkpoint.job_id
                JOIN batch_jobs job ON job.id=checkpoint.job_id
                WHERE run.id=:run_id AND run.status='waiting_for_user'
                  AND checkpoint.parked_at IS NOT NULL AND checkpoint.started_at IS NULL
                  AND wait.protocol='foreground_v1' AND job.status IN ('queued','processing')
            )
        """),
            {"run_id": run_id},
        )
    if not valid:
        raise PermissionError("Run has no drained foreground approval checkpoint")


class ForegroundApprovalProcessor(Protocol):
    def __call__(
        self, *, job_id: str, request_payload: JsonObject, tenant_id: str, user_id: str | None
    ) -> Awaitable[None]: ...


foreground_approval_processor_slot: StartupSlot[ForegroundApprovalProcessor] = StartupSlot(
    missing="Foreground approval dispatch requires its app runtime registration"
)


def register_foreground_approval_processor(processor: ForegroundApprovalProcessor) -> None:
    foreground_approval_processor_slot.set(processor)


def foreground_approval_processor() -> ForegroundApprovalProcessor:
    return foreground_approval_processor_slot.get()


def foreground_successor_query(job_id: Any, run_id: Any) -> sa.Select:
    """Positive handoff evidence; a merely prepared later card is not a drained successor."""
    successor = ForegroundApprovalCheckpoint.__table__.alias("foreground_successor")
    return (
        sa.select(successor.c.job_id)
        .where(
            successor.c.predecessor_job_id == job_id,
            successor.c.run_id == run_id,
            successor.c.parked_at.is_not(None),
        )
        .correlate_except(successor)
    )


async def reconcile_foreground_approval_lifecycle(*, session: AsyncSession | None = None) -> int:
    """Close abandoned handoffs without re-executing an uncertain tool body.

    A caller that passes ``session`` joins its open transaction and owns the commit, so
    it also notifies the affected conversation streams after committing.
    """
    async with tenant_write_scope(session) as write_session:
        rows = (
            await write_session.execute(
                skip_locked_select(
                    sa.select(
                        BatchJob.id,
                        BatchJob.status,
                        ConversationRun.id,
                        ConversationRun.status,
                        ConversationRun.conversation_id,
                    )
                    .join(ForegroundApprovalCheckpoint, ForegroundApprovalCheckpoint.job_id == BatchJob.id)
                    .join(ApprovalDispatchWait, ApprovalDispatchWait.job_id == BatchJob.id)
                    .join(ConversationRun, ConversationRun.id == ForegroundApprovalCheckpoint.run_id)
                    .where(
                        ApprovalDispatchWait.protocol == "foreground_v1",
                        ~sa.exists(foreground_successor_query(BatchJob.id, ConversationRun.id)),
                        sa.or_(
                            sa.and_(
                                BatchJob.status == "queued",
                                ConversationRun.status.in_(("completed", "failed", "cancelled")),
                            ),
                            sa.and_(
                                BatchJob.status.in_(("completed", "failed", "cancelled", "submission_unknown")),
                                ConversationRun.status.in_(("running", "waiting_for_user")),
                            ),
                        ),
                    )
                    .order_by(BatchJob.id)
                    .limit(100),
                    of=(BatchJob, ConversationRun),
                )
            )
        ).all()
        cancelled_jobs = [job_id for job_id, job_status, *_ in rows if job_status == "queued"]
        interrupted_runs = [run_id for _, job_status, run_id, *_ in rows if job_status != "queued"]
        if cancelled_jobs:
            await write_session.execute(
                sa.update(BatchJob)
                .where(BatchJob.id.in_(cancelled_jobs))
                .values(status="cancelled", completed_at=sa.func.now())
            )
        if interrupted_runs:
            await write_session.execute(
                sa.update(ConversationRun)
                .where(ConversationRun.id.in_(interrupted_runs))
                .values(
                    status="failed",
                    completed_at=sa.func.timezone("UTC", sa.func.clock_timestamp()),
                    updated_at=sa.func.timezone("UTC", sa.func.clock_timestamp()),
                    error_info={
                        "error_type": "ForegroundApprovalOutcomeUnknown",
                        "error_message": (
                            "The approved continuation stopped. Inspect its recorded outcome before retrying."
                        ),
                        "terminal_outcome": "incomplete",
                    },
                )
            )
    if session is None:
        await notify_conversation_streams_changed({row[4] for row in rows})
    return len(rows)


async def capture_agent_approval_events(
    events: AsyncGenerator[Event, None], continuation: AgentApprovalContinuation
) -> AsyncGenerator[Event, None]:
    """Bind each generator step separately; tool tasks inherit only their own cursor."""
    try:
        while True:
            token = _agent_continuation.set(continuation)
            try:
                event = await anext(events)
            except StopAsyncIteration:
                return
            finally:
                _agent_continuation.reset(token)
            yield event
    finally:
        token = _agent_continuation.set(continuation)
        try:
            await events.aclose()
        finally:
            _agent_continuation.reset(token)


@contextmanager
def foreground_agent_resume_budget(
    continuation: AgentApprovalContinuation,
    *,
    root_call_id: str,
) -> Iterator[None]:
    token = _resumed_budget.set((root_call_id, continuation))
    parent_token = _agent_continuation.set(continuation.parent)
    try:
        yield
    finally:
        _resumed_budget.reset(token)
        _agent_continuation.reset(parent_token)


def resumed_foreground_turn_budget(context: ExecutionContext) -> dict[str, int | bool] | None:
    continuation = resumed_foreground_agent_continuation(context)
    return continuation.turn_budget if continuation is not None else None


def resumed_foreground_agent_continuation(context: ExecutionContext) -> AgentApprovalContinuation | None:
    saved = _resumed_budget.get()
    return (
        saved[1]
        if saved is not None and context.call_id == saved[1].invocation.call_id and context.root_call_id == saved[0]
        else None
    )


def captured_agent_approval_continuation() -> AgentApprovalContinuation | None:
    return _agent_continuation.get()
