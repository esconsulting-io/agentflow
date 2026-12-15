"""Resume an accepted foreground tool and its model continuation without replaying the request."""

from collections.abc import AsyncGenerator
from contextlib import aclosing
from dataclasses import replace
from datetime import datetime, timezone
import json
from typing import Any

from redis.exceptions import RedisError
import sqlalchemy as sa

from app.endpoints.direct_runs import _direct_tool_persisting_stream
from app.foreground_continuation import (
    _JournalSink,
    _require_accepted_agent_frames,
    _require_current_user_turn,
    _resume_accepted_agent_frame,
    _resumed_root_cancellation,
)
from framework import conversation_part_store
from framework.agents.agent_factory import AgentFactory
from framework.agents.foreground_steps import advance_foreground_step
from framework.batch.internal_wake_jobs import run_internal_wake_job
from framework.batch.job_store import mark_failed
from framework.budget.attempt_funding import AttemptFundingEvidence
from framework.budget.funder_admission import read_admission_headroom
from framework.budget.funder_authority import AuthorityConflict, AuthorityUnavailable
from framework.budget.funder_runtime import runtime_authority
from framework.cancellation import (
    OperationCancelled,
    await_with_cancellation,
)
from framework.catalog.agent_tool_assignment_service import require_active_agent_tools
from framework.catalog.execution_guard import execution_guard
from framework.context.tool_context import build_internal_proxy_principal, set_full_context
from framework.conversations.access_control_service import require_conversation_access
from framework.database.approval_dispatch_queries import foreground_successor_query
from framework.database.connection import get_async_session, get_database, tenant_context, tenant_session_scope
from framework.database.errors import DatabaseBusyError
from framework.database.job_control.job_claim import BatchJobOwnership, lock_processing_claim_in_session
from framework.database.migration_models import ApprovalDispatchWait, ForegroundApprovalCheckpoint
from framework.execution.approval_dispatch import ApprovalDispatchParked
from framework.execution.background_errors import BackgroundTurnDeferred
from framework.execution.foreground_step_recovery import ForegroundStepRecovery
from framework.execution.model_policy_snapshot import (
    require_runtime_model_policy_overlay,
    runtime_model_policy_overlay_scope,
)
from framework.execution.root_turn import RootTurnBusy, hold_root_turn
from framework.execution.root_turn_authority import bind_root_turn
from framework.execution.runtime_budget_snapshot import require_runtime_budget_context
from framework.execution.runtime_partition import bound_scope_partition
from framework.execution.runtime_scope_snapshot import require_runtime_scope_snapshot
from framework.execution_contract import (
    FILLED_ARGUMENTS_KEY,
    build_execution_part_id,
    build_execution_response_part_id,
    execution_status_for_terminal_outcome,
)
from framework.models.approval_models import ApprovalRequest
from framework.models.executable import Event
from framework.observability.enhanced_logger import get_logger
from framework.observability.usage_context import set_agent_name
from framework.services.agent_chat_runtime import consume_agent_chat_stream, settle_conversation_run
from framework.services.approval_manager import ensure_dispatch_approval_card
from framework.services.conversation_service import ConversationService
from framework.services.foreground_approvals import ForegroundApprovalCheckpointData, park_foreground_approval
from framework.streaming.run_event_journal import RunEventJournal, RunReplayExpired
from framework.tools.approval_dispatch_waits import approval_policy_for_dispatch
from framework.tools.runtime_context import ToolRuntimeSnapshot, build_tool_runtime_context
from framework.tools.tool import Tool
from framework.utils.json_types import JsonObject
from framework.utils.redis_pool import get_shared_redis

logger = get_logger()


async def process_foreground_approval_job(
    *, job_id: str, request_payload: JsonObject, tenant_id: str, user_id: str | None
) -> None:
    if user_id is None:
        raise PermissionError("Foreground approval has no original recipient")
    async with tenant_context(tenant_id):

        async def execute(claim: BatchJobOwnership) -> dict[str, Any]:
            budget = require_runtime_budget_context(request_payload, owner="foreground approval")
            scope = require_runtime_scope_snapshot(request_payload, owner="foreground approval")
            overlay = require_runtime_model_policy_overlay(request_payload, owner="foreground approval")
            principal = build_internal_proxy_principal(
                tenant_id=tenant_id, user_id=user_id, runtime_budget_context=budget, runtime_scope_snapshot=scope
            )
            set_full_context(bearer_token=None, auth_principal=principal)
            async with tenant_session_scope(None) as session:
                await lock_processing_claim_in_session(session, claim)
                checkpoint_row = (
                    await session.execute(
                        sa.select(
                            ForegroundApprovalCheckpoint,
                            sa.exists(foreground_successor_query(job_id, ForegroundApprovalCheckpoint.run_id)),
                        ).where(ForegroundApprovalCheckpoint.job_id == job_id)
                    )
                ).one_or_none()
                saved, handed_off = checkpoint_row if checkpoint_row is not None else (None, False)
                wait = await session.get(ApprovalDispatchWait, job_id)
                if saved is None or wait is None or wait.protocol != "foreground_v1":
                    raise PermissionError("Foreground approval checkpoint is missing")
                if saved.run_id != request_payload["run_id"] or wait.approval_id != request_payload["approval_wait_id"]:
                    raise PermissionError("Foreground approval dispatch identity changed")
                checkpoint = ForegroundApprovalCheckpointData.model_validate(saved.checkpoint)
                request = ApprovalRequest.model_validate_json(json.dumps(wait.request))
                original_generation = saved.original_writer["issuer"]["generation"]
                started = saved.started_at is not None
                additional_wait = saved.predecessor_job_id is not None
                step = ForegroundStepRecovery.model_validate(saved.step_recovery) if saved.step_recovery else None
            cursor = checkpoint.agent_continuation
            tool_parent_call_id = cursor.invocation.call_id if cursor is not None else None
            principal = principal.model_copy(
                update={"email": checkpoint.user_email, "name": checkpoint.user_display_name}
            )
            set_full_context(bearer_token=None, auth_principal=principal)
            run = await ConversationService.get_run(saved.run_id)
            if run is None:
                raise PermissionError("Foreground approval run is unavailable")
            if run.status in {"completed", "failed", "cancelled"}:
                return {"run_status": run.status}
            if handed_off:
                return {"run_status": run.status}
            if started and (step is None or step.phase not in {"prepared", "tool_complete"}):
                await settle_conversation_run(
                    run_id=run.id,
                    status="failed",
                    error_info={
                        "error_type": "ForegroundApprovalOutcomeUnknown",
                        "error_message": (
                            "The approved execution was interrupted. Inspect its recorded outcome before retrying."
                        ),
                        "terminal_outcome": "incomplete",
                    },
                )
                await mark_failed(claim, "Foreground approval outcome is unknown; automatic replay refused")
                return {"run_status": "failed"}
            if request.call_id is None or run.root_call_id is None:
                raise PermissionError("Foreground approval has no exact tool/root identity")
            call_id, root_call_id = request.call_id, run.root_call_id
            if (
                request.user_id != user_id
                or request.conversation_id != run.conversation_id
                or (checkpoint.kind == "direct_tool" and call_id != root_call_id)
                or (checkpoint.kind == "agent_tool" and call_id == root_call_id)
                or checkpoint.agent_id != request_payload["agent_id"]
            ):
                raise PermissionError("Foreground approval recipient or run changed")
            if additional_wait and checkpoint.agent_continuation is not None:
                try:
                    await read_admission_headroom(
                        get_async_session,
                        runtime_authority(),
                        funding=AttemptFundingEvidence(
                            tenant_id=tenant_id,
                            user_id=user_id,
                            principal_type=principal.principal_kind,
                            context=budget,
                            captured_at=datetime.now(timezone.utc),
                        ),
                    )
                except AuthorityConflict:
                    raise
                except AuthorityUnavailable as exc:
                    raise BackgroundTurnDeferred("Foreground approval awaits budget projection recovery") from exc
            _persisted, decision = await ensure_dispatch_approval_card(request)
            if decision is None:
                raise BackgroundTurnDeferred("Foreground approval still awaits its original recipient")
            conversation = await ConversationService.get_conversation(run.conversation_id)
            if conversation is None:
                raise PermissionError("Foreground approval conversation is unavailable")
            with bound_scope_partition(conversation.scope_partition_key, creation_scope=conversation.creation_scope):
                try:
                    async with (
                        hold_root_turn(
                            tenant_id=tenant_id,
                            conversation_id=conversation.id,
                            run_id=run.id,
                            approval_resume_job_id=job_id,
                            acquisition_timeout_seconds=0,
                        ) as lease,
                        _resumed_root_cancellation(
                            root_call_id, tenant_id=tenant_id, user_id=user_id
                        ) as cancellation_token,
                    ):
                        with bind_root_turn(lease), runtime_model_policy_overlay_scope(overlay):
                            if cancellation_token.is_set():
                                stopped = OperationCancelled(root_call_id, cancellation_token=cancellation_token)
                                if execution_status_for_terminal_outcome(stopped.terminal_outcome) == "cancelled":
                                    await settle_conversation_run(run_id=run.id, status="cancelled")
                                raise stopped
                            seq = await conversation_part_store.reserve_conversation_part_seq_block(conversation.id)

                            async def authorized_events() -> AsyncGenerator[Event, None]:
                                try:
                                    await require_conversation_access(
                                        conversation.id, user_id, required_access_level="editor"
                                    )
                                    if checkpoint.agent_continuation is not None:
                                        await _require_current_user_turn(
                                            conversation.id, checkpoint.agent_continuation.user_message_seq
                                        )
                                        accepted_agents = await _require_accepted_agent_frames(
                                            checkpoint.agent_continuation
                                        )
                                        agent = accepted_agents[checkpoint.agent_id]
                                    else:
                                        agent = await AgentFactory.create_from_db(checkpoint.agent_id)
                                    tool = agent.tool_manager.get_tool(request.tool_name)
                                    if not isinstance(tool, Tool) or tool.auth == "user":
                                        raise PermissionError(
                                            "Foreground approval tool is unavailable for durable execution"
                                        )
                                    await require_active_agent_tools(
                                        await get_database(),
                                        checkpoint.tool_assignment_agent_id,
                                        [tool.name],
                                        checkpoint.tool_policy_fingerprints,
                                    )
                                    part = await ConversationService.get_conversation_part(
                                        checkpoint.request_part_id, conversation_id=conversation.id
                                    )
                                    if (
                                        part is None
                                        or part.call_id != call_id
                                        or part.root_call_id != root_call_id
                                        or part.parent_call_id != tool_parent_call_id
                                        or part.part_type != "tool_request"
                                        or part.replaced_at is not None
                                        or not isinstance(part.input_data, dict)
                                    ):
                                        raise PermissionError(
                                            "Foreground approval lost its exact persisted tool request"
                                        )
                                    runtime_context = ToolRuntimeSnapshot.from_payload(
                                        checkpoint.tool_runtime
                                    ).to_request_context()
                                    runtime_context.budget_context = budget
                                    set_agent_name(agent.name)
                                    runtime = build_tool_runtime_context(
                                        call_id=call_id,
                                        parent_call_id=tool_parent_call_id,
                                        root_call_id=root_call_id,
                                        conversation_id=conversation.id,
                                        message_id=checkpoint.message_id,
                                        agent_id=checkpoint.agent_id,
                                        request_context=runtime_context,
                                    )
                                    runtime = replace(
                                        runtime,
                                        identity=replace(
                                            runtime.identity,
                                            user_email=checkpoint.user_email,
                                            user_display_name=checkpoint.user_display_name,
                                        ),
                                    )

                                    async def revalidate() -> None:
                                        await require_conversation_access(
                                            conversation.id, user_id, required_access_level="editor"
                                        )
                                        await require_active_agent_tools(
                                            await get_database(),
                                            checkpoint.tool_assignment_agent_id,
                                            [tool.name],
                                            checkpoint.tool_policy_fingerprints,
                                        )

                                        await advance_foreground_step(job_id, phase="tool_dispatching")

                                    if step is not None and step.phase == "tool_complete":
                                        return  # The canonical response is reloaded below; never re-enter its tool.
                                    events = tool.run(
                                        input=json.dumps(part.input_data),
                                        user_id=user_id,
                                        call_id=call_id,
                                        parent_call_id=tool_parent_call_id,
                                        root_call_id=root_call_id,
                                        conversation_id=conversation.id,
                                        message_id=checkpoint.message_id,
                                        stream=True,
                                        cancellation_token=cancellation_token,
                                        initial_seq=seq,
                                        seq_block_end=seq + conversation_part_store.DEFAULT_SEQ_BLOCK_SIZE,
                                        persist_trace_phases=checkpoint.persist_trace_phases,
                                        runtime=runtime,
                                        approval_config_override=await approval_policy_for_dispatch(
                                            job_id, request.id, call_id
                                        ),
                                        filled_arguments=part.extra_metadata.get(FILLED_ARGUMENTS_KEY, {}),
                                        locked_arguments=agent.tool_manager.get_locked_arguments(tool.name),
                                        on_approved=revalidate,
                                        execution_guard=execution_guard(
                                            agent_id=checkpoint.tool_assignment_agent_id,
                                            tool_names={tool.name},
                                            expected_tool_fingerprints=checkpoint.tool_policy_fingerprints,
                                        ),
                                    )
                                    async with aclosing(events) as owned:
                                        async for event in owned:
                                            yield event
                                except Exception as exc:  # noqa: BLE001 - settle the admitted request without entering its body
                                    logger.warning(
                                        "Approved foreground execution could not continue",
                                        event="foreground_approval.execution_failed",
                                        data={"call_id": call_id, "error_type": type(exc).__name__},
                                        exc_info=True,
                                    )
                                    yield Event.error(
                                        call_id=call_id,
                                        parent_call_id=tool_parent_call_id,
                                        root_call_id=root_call_id,
                                        seq=seq,
                                        error_type=type(exc).__name__,
                                        error_message="The approved execution could not continue safely.",
                                    )

                            events = authorized_events()
                            if step is None or step.phase != "tool_complete":
                                events = _direct_tool_persisting_stream(
                                    event_generator=events,
                                    conversation_id=conversation.id,
                                    call_id=call_id,
                                    execution_part_started=True,
                                    apply_completion=checkpoint.kind == "agent_tool",
                                )
                            if checkpoint.kind == "agent_tool":
                                events = _continue_agent_after_approved_tool(
                                    tool_events=events,
                                    checkpoint=checkpoint,
                                    conversation_id=conversation.id,
                                    root_call_id=root_call_id,
                                    user_id=user_id,
                                    budget=budget,
                                    job_id=job_id,
                                    cancellation_token=cancellation_token,
                                )
                            redis = await get_shared_redis()
                            journal = (
                                RunEventJournal(redis, tenant_id, conversation.id, root_call_id, run_id=run.id)
                                if redis is not None
                                else None
                            )
                            if journal is not None:
                                try:
                                    async with tenant_session_scope(None) as session:
                                        current = await session.get(ForegroundApprovalCheckpoint, job_id)
                                        adopted = (
                                            ForegroundStepRecovery.model_validate(current.step_recovery)
                                            if current is not None and current.step_recovery is not None
                                            else None
                                        )
                                    if adopted is not None:
                                        await journal.recover(previous_generations=adopted.generations[:-1])
                                    else:
                                        await journal.resume(previous_generation=original_generation)
                                except (RedisError, TimeoutError, RunReplayExpired):
                                    journal = None
                            outcome = await await_with_cancellation(
                                consume_agent_chat_stream(
                                    event_generator=events,
                                    sink=_JournalSink(journal, trace=checkpoint.persist_trace_phases),
                                    conversation_id=conversation.id,
                                    user_id=user_id,
                                    tenant_name=tenant_id,
                                    agent_id=checkpoint.agent_id,
                                    root_call_id=root_call_id,
                                    lock_lease=None,
                                    conversation_run_id=run.id,
                                    schedule_memory=False,
                                ),
                                cancellation_token=cancellation_token,
                                call_id=root_call_id,
                            )
                            return {"run_status": outcome.status}
                except RootTurnBusy as exc:
                    raise BackgroundTurnDeferred("Foreground approval is waiting for its root turn") from exc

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
