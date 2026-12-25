"""Recover an ordinary completed join through the normal Agent and chat finalizer."""

from contextlib import aclosing
from typing import Any

from redis.exceptions import RedisError

from agentflow_core.agents.foreground_continuations import ForegroundContinuationData
from agentflow_core.app.foreground_continuation import (
    _JournalSink,
    _require_accepted_agent_frames,
    _require_current_user_turn,
    _resume_accepted_agent_frame,
    _resumed_root_cancellation,
)
from agentflow_core.batch.internal_wake_jobs import run_internal_wake_job
from agentflow_core.cancellation import OperationCancelled, await_with_cancellation
from agentflow_core.chat_runs.agent_chat_runtime import consume_agent_chat_stream, settle_conversation_run
from agentflow_core.context.tool_context import build_internal_proxy_principal, set_full_context
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversations.access_control_service import require_conversation_access
from agentflow_core.database.connection import tenant_context, tenant_session_scope
from agentflow_core.database.job_control.job_claim import BatchJobOwnership, lock_processing_claim_in_session
from agentflow_core.database.migration_models import ForegroundContinuation
from agentflow_core.execution.background_errors import BackgroundTurnDeferred
from agentflow_core.execution.model_policy_snapshot import (
    require_runtime_model_policy_overlay,
    runtime_model_policy_overlay_scope,
)
from agentflow_core.execution.root_turn import RootTurnBusy, hold_root_turn
from agentflow_core.execution.root_turn_authority import bind_root_turn
from agentflow_core.execution.runtime_budget_snapshot import require_runtime_budget_context
from agentflow_core.execution.runtime_partition import bound_scope_partition
from agentflow_core.execution.runtime_scope_snapshot import require_runtime_scope_snapshot
from agentflow_core.execution_contract import execution_status_for_terminal_outcome
from agentflow_core.streaming.run_event_journal import RunEventJournal, RunReplayExpired
from agentflow_core.utils.json_types import JsonObject
from agentflow_core.utils.redis_pool import get_shared_redis


async def process_foreground_continuation_job(
    *, job_id: str, request_payload: JsonObject, tenant_id: str, user_id: str | None
) -> None:
    if user_id is None:
        raise PermissionError("Foreground continuation requires its original human actor")
    async with tenant_context(tenant_id):

        async def work(claim: BatchJobOwnership) -> dict[str, Any]:
            budget = require_runtime_budget_context(request_payload, owner="foreground continuation")
            scope = require_runtime_scope_snapshot(request_payload, owner="foreground continuation")
            overlay = require_runtime_model_policy_overlay(request_payload, owner="foreground continuation")
            principal = build_internal_proxy_principal(
                tenant_id=tenant_id, user_id=user_id, runtime_budget_context=budget, runtime_scope_snapshot=scope
            )
            set_full_context(bearer_token=None, auth_principal=principal)
            async with tenant_session_scope(None) as session:
                await lock_processing_claim_in_session(session, claim)
                saved = await session.get(ForegroundContinuation, request_payload["run_id"])
                if saved is None or saved.job_id != job_id:
                    return {"status": "superseded"}
                checkpoint = ForegroundContinuationData.model_validate(saved.checkpoint)
                if saved.phase != "joined":
                    return {"status": "outcome_unknown"}  # Never replay paid preparation/model or tool dispatch.
            run = await ConversationService.get_run(saved.run_id)
            if run is None or run.status != "running":
                return {"status": "settled"}
            if (
                run.user_id != user_id
                or run.root_call_id is None
                or run.root_call_id != checkpoint.cursor.invocation.call_id
            ):
                raise PermissionError("Foreground continuation actor or root changed")
            root_call_id = run.root_call_id
            principal = principal.model_copy(
                update={"email": checkpoint.user_email, "name": checkpoint.user_display_name}
            )
            set_full_context(bearer_token=None, auth_principal=principal)
            conversation = await ConversationService.get_conversation(run.conversation_id)
            if conversation is None:
                raise PermissionError("Foreground continuation conversation is unavailable")
            with bound_scope_partition(conversation.scope_partition_key, creation_scope=conversation.creation_scope):
                try:
                    async with (
                        hold_root_turn(
                            tenant_id=tenant_id,
                            conversation_id=conversation.id,
                            run_id=run.id,
                            continuation_job_id=job_id,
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

                            async def authorized_events():
                                if cancellation_token.is_set():
                                    raise OperationCancelled(root_call_id, cancellation_token=cancellation_token)
                                await require_conversation_access(
                                    conversation.id, user_id, required_access_level="editor"
                                )
                                await _require_current_user_turn(conversation.id, checkpoint.cursor.user_message_seq)
                                agents = await _require_accepted_agent_frames(checkpoint.cursor)
                                agent = agents[checkpoint.cursor.invocation.definition.agent_id]
                                async with aclosing(
                                    _resume_accepted_agent_frame(
                                        agent=agent,
                                        cursor=checkpoint.cursor,
                                        message_id=checkpoint.message_id,
                                        persist_trace_phases=checkpoint.persist_trace_phases,
                                        conversation_id=conversation.id,
                                        root_call_id=root_call_id,
                                        user_id=user_id,
                                        budget=budget,
                                        cancellation_token=cancellation_token,
                                    )
                                ) as events:
                                    async for event in events:
                                        yield event

                            redis = await get_shared_redis()
                            journal = (
                                RunEventJournal(redis, tenant_id, conversation.id, root_call_id, run_id=run.id)
                                if redis is not None
                                else None
                            )
                            if journal is not None:
                                async with tenant_session_scope(None) as session:
                                    adopted = await session.get(ForegroundContinuation, run.id)
                                    if adopted is None or adopted.job_id != job_id:
                                        raise PermissionError("Foreground recovery ticket was replaced")
                                    generations = adopted.generations
                                try:
                                    await journal.recover(previous_generations=generations[:-1])
                                except (RedisError, TimeoutError, RunReplayExpired):
                                    journal = None
                            outcome = await await_with_cancellation(
                                consume_agent_chat_stream(
                                    event_generator=authorized_events(),
                                    sink=_JournalSink(journal, trace=checkpoint.persist_trace_phases),
                                    conversation_id=conversation.id,
                                    user_id=user_id,
                                    tenant_name=tenant_id,
                                    agent_id=checkpoint.cursor.invocation.definition.agent_id,
                                    root_call_id=root_call_id,
                                    lock_lease=None,
                                    conversation_run_id=run.id,
                                    schedule_memory=False,
                                ),
                                cancellation_token=cancellation_token,
                                call_id=root_call_id,
                            )
                            return {"status": outcome.status}
                except RootTurnBusy as exc:
                    raise BackgroundTurnDeferred("Foreground continuation still has a live root owner") from exc

        await run_internal_wake_job(
            job_id=job_id, tenant_id=tenant_id, user_id=user_id, role="foreground continuation", work=work
        )
