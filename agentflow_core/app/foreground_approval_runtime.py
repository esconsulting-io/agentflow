"""Resume an accepted foreground tool and its model continuation without replaying the request."""

from collections.abc import AsyncGenerator
from contextlib import aclosing
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import json
from typing import Any

from redis.exceptions import RedisError
import sqlalchemy as sa

from agentflow_core import conversation_part_store
from agentflow_core.agents.agent_factory import AgentFactory
from agentflow_core.agents.foreground_steps import advance_foreground_step
from agentflow_core.app.endpoints.direct_runs import _direct_tool_persisting_stream
from agentflow_core.app.foreground_continuation import (
    _JournalSink,
    _require_accepted_agent_frames,
    _require_current_user_turn,
    _resume_accepted_agent_frame,
    _resumed_root_cancellation,
)
from agentflow_core.batch.internal_wake_jobs import run_internal_wake_job
from agentflow_core.batch.job_store import mark_failed
from agentflow_core.budget.attempt_funding import AttemptFundingEvidence
from agentflow_core.budget.funder_admission import read_admission_headroom
from agentflow_core.budget.funder_authority import AuthorityConflict, AuthorityUnavailable
from agentflow_core.budget.funder_runtime import runtime_authority
from agentflow_core.cancellation import (
    OperationCancelled,
    await_with_cancellation,
)
from agentflow_core.catalog.agent_tool_assignment_service import require_active_agent_tools
from agentflow_core.catalog.execution_guard import execution_guard
from agentflow_core.chat_runs.agent_chat_runtime import consume_agent_chat_stream, settle_conversation_run
from agentflow_core.context.tool_context import build_internal_proxy_principal, set_full_context
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversations.access_control_service import require_conversation_access
from agentflow_core.database.approval_dispatch_queries import foreground_successor_query
from agentflow_core.database.connection import get_async_session, get_database, tenant_context, tenant_session_scope
from agentflow_core.database.errors import DatabaseBusyError
from agentflow_core.database.job_control.job_claim import BatchJobOwnership, lock_processing_claim_in_session
from agentflow_core.database.migration_models import ApprovalDispatchWait, ForegroundApprovalCheckpoint
from agentflow_core.execution.approval_dispatch import ApprovalDispatchParked
from agentflow_core.execution.background_errors import BackgroundTurnDeferred
from agentflow_core.execution.foreground_step_recovery import ForegroundStepRecovery
from agentflow_core.execution.model_policy_snapshot import (
    require_runtime_model_policy_overlay,
    runtime_model_policy_overlay_scope,
)
from agentflow_core.execution.root_turn import RootTurnBusy, hold_root_turn
from agentflow_core.execution.root_turn_authority import bind_root_turn
from agentflow_core.execution.runtime_budget_snapshot import require_runtime_budget_context
from agentflow_core.execution.runtime_partition import bound_scope_partition
from agentflow_core.execution.runtime_scope_snapshot import require_runtime_scope_snapshot
from agentflow_core.execution_contract import (
    FILLED_ARGUMENTS_KEY,
    build_execution_part_id,
    build_execution_response_part_id,
    execution_status_for_terminal_outcome,
)
from agentflow_core.models.approval_models import ApprovalRequest
from agentflow_core.models.executable import Event
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.usage_context import set_agent_name
from agentflow_core.streaming.run_event_journal import RunEventJournal, RunReplayExpired
from agentflow_core.tools.approval_dispatch_waits import approval_policy_for_dispatch
from agentflow_core.tools.approval_manager import ensure_dispatch_approval_card
from agentflow_core.tools.foreground_approvals import ForegroundApprovalCheckpointData, park_foreground_approval
from agentflow_core.tools.runtime_context import ToolRuntimeSnapshot, build_tool_runtime_context
from agentflow_core.tools.tool import Tool
from agentflow_core.utils.json_types import JsonObject
from agentflow_core.utils.redis_pool import get_shared_redis

logger = get_logger()


async def process_foreground_approval_job(
    *, job_id: str, request_payload: JsonObject, tenant_id: str, user_id: str | None
) -> None:
    if user_id is None:
        raise PermissionError("Foreground approval has no original recipient")
    async with tenant_context(tenant_id):

        async def execute(claim: BatchJobOwnership) -> dict[str, Any]:
            return await _ForegroundApproval(
                claim=claim, request_payload=request_payload, tenant_id=tenant_id, user_id=user_id, job_id=job_id
            ).execute()

        async def work(claim: BatchJobOwnership) -> dict[str, Any]:
            try:
                return await execute(claim)
            except DatabaseBusyError as exc:
                # Before start this is safe to retry; after start the persisted
                # checkpoint refuses body replay and records an unknown outcome.
                raise BackgroundTurnDeferred("Foreground approval awaits database capacity") from exc

        await run_internal_wake_job(
            job_id=job_id,
            tenant_id=tenant_id,
            user_id=user_id,
            role="foreground approval",
            work=work,
            max_attempts=3,
        )


@dataclass(eq=False, repr=False)
class _ForegroundApproval:
    """Resume one foreground approval under its processing claim and root turn lease."""

    claim: BatchJobOwnership
    request_payload: JsonObject
    tenant_id: str
    user_id: str
    job_id: str

    async def execute(self) -> dict[str, Any]:
        self.budget = require_runtime_budget_context(self.request_payload, owner="foreground approval")
        scope = require_runtime_scope_snapshot(self.request_payload, owner="foreground approval")
        self.overlay = require_runtime_model_policy_overlay(self.request_payload, owner="foreground approval")
        principal = build_internal_proxy_principal(
            tenant_id=self.tenant_id,
            user_id=self.user_id,
            runtime_budget_context=self.budget,
            runtime_scope_snapshot=scope,
        )
        set_full_context(bearer_token=None, auth_principal=principal)
        async with tenant_session_scope(None) as session:
            await lock_processing_claim_in_session(session, self.claim)
            checkpoint_row = (
                await session.execute(
                    sa.select(
                        ForegroundApprovalCheckpoint,
                        sa.exists(foreground_successor_query(self.job_id, ForegroundApprovalCheckpoint.run_id)),
                    ).where(ForegroundApprovalCheckpoint.job_id == self.job_id)
                )
            ).one_or_none()
            saved, handed_off = checkpoint_row if checkpoint_row is not None else (None, False)
            wait = await session.get(ApprovalDispatchWait, self.job_id)
            if saved is None or wait is None or wait.protocol != "foreground_v1":
                raise PermissionError("Foreground approval checkpoint is missing")
            if (
                saved.run_id != self.request_payload["run_id"]
                or wait.approval_id != self.request_payload["approval_wait_id"]
            ):
                raise PermissionError("Foreground approval dispatch identity changed")
            self.checkpoint = ForegroundApprovalCheckpointData.model_validate(saved.checkpoint)
            self.request = ApprovalRequest.model_validate_json(json.dumps(wait.request))
            self.original_generation = saved.original_writer["issuer"]["generation"]
            started = saved.started_at is not None
            additional_wait = saved.predecessor_job_id is not None
            self.step = ForegroundStepRecovery.model_validate(saved.step_recovery) if saved.step_recovery else None
        cursor = self.checkpoint.agent_continuation
        self.tool_parent_call_id = cursor.invocation.call_id if cursor is not None else None
        principal = principal.model_copy(
            update={"email": self.checkpoint.user_email, "name": self.checkpoint.user_display_name}
        )
        set_full_context(bearer_token=None, auth_principal=principal)
        run = await ConversationService.get_run(saved.run_id)
        if run is None:
            raise PermissionError("Foreground approval run is unavailable")
        self.run = run
        if self.run.status in {"completed", "failed", "cancelled"}:
            return {"run_status": self.run.status}
        if handed_off:
            return {"run_status": self.run.status}
        if started and (self.step is None or self.step.phase not in {"prepared", "tool_complete"}):
            await settle_conversation_run(
                run_id=self.run.id,
                status="failed",
                error_info={
                    "error_type": "ForegroundApprovalOutcomeUnknown",
                    "error_message": (
                        "The approved execution was interrupted. Inspect its recorded outcome before retrying."
                    ),
                    "terminal_outcome": "incomplete",
                },
            )
            await mark_failed(self.claim, "Foreground approval outcome is unknown; automatic replay refused")
            return {"run_status": "failed"}
        if self.request.call_id is None or self.run.root_call_id is None:
            raise PermissionError("Foreground approval has no exact tool/root identity")
        self.call_id, self.root_call_id = self.request.call_id, self.run.root_call_id
        if (
            self.request.user_id != self.user_id
            or self.request.conversation_id != self.run.conversation_id
            or (self.checkpoint.kind == "direct_tool" and self.call_id != self.root_call_id)
            or (self.checkpoint.kind == "agent_tool" and self.call_id == self.root_call_id)
            or self.checkpoint.agent_id != self.request_payload["agent_id"]
        ):
            raise PermissionError("Foreground approval recipient or run changed")
        if additional_wait and self.checkpoint.agent_continuation is not None:
            try:
                await read_admission_headroom(
                    get_async_session,
                    runtime_authority(),
                    funding=AttemptFundingEvidence(
                        tenant_id=self.tenant_id,
                        user_id=self.user_id,
                        principal_type=principal.principal_kind,
                        context=self.budget,
                        captured_at=datetime.now(timezone.utc),
                    ),
                )
            except AuthorityConflict:
                raise
            except AuthorityUnavailable as exc:
                raise BackgroundTurnDeferred("Foreground approval awaits budget projection recovery") from exc
        _persisted, decision = await ensure_dispatch_approval_card(self.request)
        if decision is None:
            raise BackgroundTurnDeferred("Foreground approval still awaits its original recipient")
        conversation = await ConversationService.get_conversation(self.run.conversation_id)
        if conversation is None:
            raise PermissionError("Foreground approval conversation is unavailable")
        self.conversation = conversation
        return await self._resume_turn()

    async def _tool_events(self, cancellation_token, seq) -> AsyncGenerator[Event, None]:
        try:
            await require_conversation_access(self.conversation.id, self.user_id, required_access_level="editor")
            if self.checkpoint.agent_continuation is not None:
                await _require_current_user_turn(
                    self.conversation.id, self.checkpoint.agent_continuation.user_message_seq
                )
                accepted_agents = await _require_accepted_agent_frames(self.checkpoint.agent_continuation)
                agent = accepted_agents[self.checkpoint.agent_id]
            else:
                agent = await AgentFactory.create_from_db(self.checkpoint.agent_id)
            tool = agent.tool_manager.get_tool(self.request.tool_name)
            if not isinstance(tool, Tool) or tool.auth == "user":
                raise PermissionError("Foreground approval tool is unavailable for durable execution")
            await require_active_agent_tools(
                await get_database(),
                self.checkpoint.tool_assignment_agent_id,
                [tool.name],
                self.checkpoint.tool_policy_fingerprints,
            )
            part = await ConversationService.get_conversation_part(
                self.checkpoint.request_part_id, conversation_id=self.conversation.id
            )
            if (
                part is None
                or part.call_id != self.call_id
                or part.root_call_id != self.root_call_id
                or part.parent_call_id != self.tool_parent_call_id
                or part.part_type != "tool_request"
                or part.replaced_at is not None
                or not isinstance(part.input_data, dict)
            ):
                raise PermissionError("Foreground approval lost its exact persisted tool request")
            runtime_context = ToolRuntimeSnapshot.from_payload(self.checkpoint.tool_runtime).to_request_context()
            runtime_context.budget_context = self.budget
            set_agent_name(agent.name)
            runtime = build_tool_runtime_context(
                call_id=self.call_id,
                parent_call_id=self.tool_parent_call_id,
                root_call_id=self.root_call_id,
                conversation_id=self.conversation.id,
                message_id=self.checkpoint.message_id,
                agent_id=self.checkpoint.agent_id,
                request_context=runtime_context,
            )
            runtime = replace(
                runtime,
                identity=replace(
                    runtime.identity,
                    user_email=self.checkpoint.user_email,
                    user_display_name=self.checkpoint.user_display_name,
                ),
            )

            async def revalidate() -> None:
                await require_conversation_access(self.conversation.id, self.user_id, required_access_level="editor")
                await require_active_agent_tools(
                    await get_database(),
                    self.checkpoint.tool_assignment_agent_id,
                    [tool.name],
                    self.checkpoint.tool_policy_fingerprints,
                )

                await advance_foreground_step(self.job_id, phase="tool_dispatching")

            if self.step is not None and self.step.phase == "tool_complete":
                return  # The canonical response is reloaded below; never re-enter its tool.
            events = tool.run(
                input=json.dumps(part.input_data),
                user_id=self.user_id,
                call_id=self.call_id,
                parent_call_id=self.tool_parent_call_id,
                root_call_id=self.root_call_id,
                conversation_id=self.conversation.id,
                message_id=self.checkpoint.message_id,
                stream=True,
                cancellation_token=cancellation_token,
                initial_seq=seq,
                seq_block_end=seq + conversation_part_store.DEFAULT_SEQ_BLOCK_SIZE,
                persist_trace_phases=self.checkpoint.persist_trace_phases,
                runtime=runtime,
                approval_config_override=await approval_policy_for_dispatch(self.job_id, self.request.id, self.call_id),
                filled_arguments=part.extra_metadata.get(FILLED_ARGUMENTS_KEY, {}),
                locked_arguments=agent.tool_manager.get_locked_arguments(tool.name),
                on_approved=revalidate,
                execution_guard=execution_guard(
                    agent_id=self.checkpoint.tool_assignment_agent_id,
                    tool_names={tool.name},
                    expected_tool_fingerprints=self.checkpoint.tool_policy_fingerprints,
                ),
            )
            async with aclosing(events) as owned:
                async for event in owned:
                    yield event
        except Exception as exc:  # noqa: BLE001 - settle the admitted request without entering its body
            logger.warning(
                "Approved foreground execution could not continue",
                event="foreground_approval.execution_failed",
                data={"call_id": self.call_id, "error_type": type(exc).__name__},
                exc_info=True,
            )
            yield Event.error(
                call_id=self.call_id,
                parent_call_id=self.tool_parent_call_id,
                root_call_id=self.root_call_id,
                seq=seq,
                error_type=type(exc).__name__,
                error_message="The approved execution could not continue safely.",
            )

    async def _recover_journal(self) -> RunEventJournal | None:
        redis = await get_shared_redis()
        journal = (
            RunEventJournal(redis, self.tenant_id, self.conversation.id, self.root_call_id, run_id=self.run.id)
            if redis is not None
            else None
        )
        if journal is not None:
            try:
                async with tenant_session_scope(None) as session:
                    current = await session.get(ForegroundApprovalCheckpoint, self.job_id)
                    adopted = (
                        ForegroundStepRecovery.model_validate(current.step_recovery)
                        if current is not None and current.step_recovery is not None
                        else None
                    )
                if adopted is not None:
                    await journal.recover(previous_generations=adopted.generations[:-1])
                else:
                    await journal.resume(previous_generation=self.original_generation)
            except (RedisError, TimeoutError, RunReplayExpired):
                journal = None
        return journal

    async def _resume_turn(self) -> dict[str, Any]:
        conversation = self.conversation
        with bound_scope_partition(conversation.scope_partition_key, creation_scope=conversation.creation_scope):
            try:
                async with (
                    hold_root_turn(
                        tenant_id=self.tenant_id,
                        conversation_id=conversation.id,
                        run_id=self.run.id,
                        approval_resume_job_id=self.job_id,
                        acquisition_timeout_seconds=0,
                    ) as lease,
                    _resumed_root_cancellation(
                        self.root_call_id, tenant_id=self.tenant_id, user_id=self.user_id
                    ) as cancellation_token,
                ):
                    with bind_root_turn(lease), runtime_model_policy_overlay_scope(self.overlay):
                        if cancellation_token.is_set():
                            stopped = OperationCancelled(self.root_call_id, cancellation_token=cancellation_token)
                            if execution_status_for_terminal_outcome(stopped.terminal_outcome) == "cancelled":
                                await settle_conversation_run(run_id=self.run.id, status="cancelled")
                            raise stopped
                        seq = await conversation_part_store.reserve_conversation_part_seq_block(conversation.id)

                        events = self._tool_events(cancellation_token, seq)
                        if self.step is None or self.step.phase != "tool_complete":
                            events = _direct_tool_persisting_stream(
                                event_generator=events,
                                conversation_id=conversation.id,
                                call_id=self.call_id,
                                execution_part_started=True,
                                apply_completion=self.checkpoint.kind == "agent_tool",
                            )
                        if self.checkpoint.kind == "agent_tool":
                            events = _continue_agent_after_approved_tool(
                                tool_events=events,
                                checkpoint=self.checkpoint,
                                conversation_id=conversation.id,
                                root_call_id=self.root_call_id,
                                user_id=self.user_id,
                                budget=self.budget,
                                job_id=self.job_id,
                                cancellation_token=cancellation_token,
                            )
                        journal = await self._recover_journal()
                        outcome = await await_with_cancellation(
                            consume_agent_chat_stream(
                                event_generator=events,
                                sink=_JournalSink(journal, trace=self.checkpoint.persist_trace_phases),
                                conversation_id=conversation.id,
                                user_id=self.user_id,
                                tenant_name=self.tenant_id,
                                agent_id=self.checkpoint.agent_id,
                                root_call_id=self.root_call_id,
                                lock_lease=None,
                                conversation_run_id=self.run.id,
                                schedule_memory=False,
                            ),
                            cancellation_token=cancellation_token,
                            call_id=self.root_call_id,
                        )
                        return {"run_status": outcome.status}
            except RootTurnBusy as exc:
                raise BackgroundTurnDeferred("Foreground approval is waiting for its root turn") from exc


async def _continue_agent_after_approved_tool(
    *,
    tool_events: AsyncGenerator[Event, None],
    checkpoint: ForegroundApprovalCheckpointData,
    conversation_id: str,
    root_call_id: str,
    user_id: str,
    budget: Any,
    job_id: str,
    cancellation_token: Any,
) -> AsyncGenerator[Event, None]:
    """Complete the recorded child, then advance the original model turn budget."""
    cursor = checkpoint.agent_continuation
    if cursor is None or checkpoint.message_id is None:
        raise PermissionError("Foreground agent approval has no accepted continuation")
    async with aclosing(tool_events) as owned:
        async for event in owned:
            yield event
    completed = await ConversationService.get_conversation_part(
        checkpoint.request_part_id, conversation_id=conversation_id
    )

    response = await ConversationService.get_conversation_part(
        build_execution_response_part_id(checkpoint.request_part_id), conversation_id=conversation_id
    )
    if completed is None or completed.status not in {"completed", "failed", "cancelled"} or response is None:
        raise RuntimeError("Approved tool result is durable but not yet applied; model continuation refused")
    await advance_foreground_step(job_id, phase="tool_complete")
    await require_conversation_access(conversation_id, user_id, required_access_level="editor")
    await _require_current_user_turn(conversation_id, cursor.user_message_seq)
    await advance_foreground_step(job_id, phase="model_dispatching")
    try:
        while cursor is not None:
            agents = await _require_accepted_agent_frames(cursor)
            invocation = cursor.invocation
            agent = agents[invocation.definition.agent_id]
            events = _resume_accepted_agent_frame(
                agent=agent,
                cursor=cursor,
                message_id=checkpoint.message_id,
                persist_trace_phases=checkpoint.persist_trace_phases,
                conversation_id=conversation_id,
                root_call_id=root_call_id,
                user_id=user_id,
                budget=budget,
                cancellation_token=cancellation_token,
            )
            if invocation.parent_call_id is not None:
                events = _direct_tool_persisting_stream(
                    event_generator=events,
                    conversation_id=conversation_id,
                    call_id=invocation.call_id,
                    execution_part_started=True,
                    apply_completion=True,
                    is_sub_agent=True,
                )
            async with aclosing(events) as owned:
                async for event in owned:
                    yield event
            if invocation.parent_call_id is not None:
                await _require_completed_frame(conversation_id, invocation.call_id)
            cursor = cursor.parent
    except ApprovalDispatchParked as parked:
        # A resumed delegated frame has no live root Agent.run wrapper. The
        # application drains it before parking the same root on its successor.

        await park_foreground_approval(parked.job_id)


async def _require_completed_frame(conversation_id: str, call_id: str) -> None:
    request_id = build_execution_part_id(conversation_id, call_id)
    request = await ConversationService.get_conversation_part(request_id, conversation_id=conversation_id)
    response = await ConversationService.get_conversation_part(
        build_execution_response_part_id(request_id), conversation_id=conversation_id
    )
    if request is None or request.status not in {"completed", "failed", "cancelled"} or response is None:
        raise RuntimeError("Delegated result is not durably applied; parent continuation refused")
