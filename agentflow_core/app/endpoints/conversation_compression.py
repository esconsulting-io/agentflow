"""Manual conversation-history compression endpoint."""

import asyncio
import contextlib

from fastapi import Depends, Path, Request
from fastapi.responses import StreamingResponse

from agentflow_core.agents.conversation_system_prompts import (
    core_memory_withdrawal_revision,
    load_latest_root_system_prompt,
)
from agentflow_core.agents.memory_checkpoint import SummaryRequest
from agentflow_core.app import agent_lab_sessions
from agentflow_core.app.agent_start_service import (
    MANUAL_COMPRESSION_MAX_WAIT_SECONDS,
    MANUAL_COMPRESSION_PROGRESS_INTERVAL_SECONDS,
)
from agentflow_core.app.authorization import RESOURCE_ACCESS, authorize
from agentflow_core.app.conversation_access import require_conversation_access
from agentflow_core.app.endpoints.conversation_compression_jobs import (
    ConversationCompressionResult,
    conversation_compression_result,
    fail_manual_compression_job,
    fail_manual_compression_job_best_effort,
    finish_manual_compression_job,
    manual_compression_job_id,
    manual_compression_job_payload,
    prepare_manual_compression_job,
)
from agentflow_core.app.endpoints.execution import router
from agentflow_core.app.endpoints.execution_principal import get_execution_principal
from agentflow_core.app.endpoints.shared import get_agent_by_id, logger
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.app.sse_admission import acquire_sse_slot_or_503
from agentflow_core.batch.job_store import run_with_processing_lease
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversations import history_rebuilder
from agentflow_core.database.job_control.job_claim import BatchJobOwnership
from agentflow_core.execution.model_policy_snapshot import runtime_model_policy_overlay_scope
from agentflow_core.execution.scoped_runtime import capture_runtime_model_policy_overlay, effective_memory_policy
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.llm.tenant_resolution import resolve_tenant_model
from agentflow_core.models.executable import Event, EventMetadata, ExecutionContext
from agentflow_core.security.redaction import exception_log_data, redact_text
from agentflow_core.settings.run_preferences import load_run_memory_capabilities
from agentflow_core.streaming.response import SSE_RESPONSE, create_sse_response
from agentflow_core.utils.async_tasks import fire_and_forget
from agentflow_core.utils.kwargs_utils import build_call_id


@router.post(
    "/agents/{agent_id}/conversations/{conversation_id}/compress",
    response_class=StreamingResponse,
    responses=SSE_RESPONSE,
    dependencies=[authorize(RESOURCE_ACCESS)],
)
async def compress_conversation_history(
    http_request: Request,
    id: str = Path(..., alias="agent_id", description="The agent id"),
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    """Compress (summarize) conversation history on-demand and stream the result.

    Loads full conversation from DB, folds everything before the latest user
    turn into the handoff summary, persists the checkpoint to conversation
    metadata, and streams progress as SSE. The full conversation_parts
    timeline is left untouched.
    """
    await require_conversation_access(
        conversation_id,
        current_user.user_id,
        required_access_level="editor",
    )
    current_user = await get_execution_principal(http_request, current_user)
    conversation = await ConversationService.get_conversation(conversation_id)
    if conversation is not None:
        await agent_lab_sessions.require_writable_agent_lab_conversation(conversation)
    background_job_id = manual_compression_job_id(
        tenant_id=current_user.tenant_name,
        user_id=current_user.user_id,
        conversation_id=conversation_id,
    )
    compression_call_id = build_call_id("compress")

    ownership = None
    try:
        ownership = await prepare_manual_compression_job(
            job_id=background_job_id,
            tenant_id=current_user.tenant_name,
            user_id=current_user.user_id,
            conversation_id=conversation_id,
            agent_id=id,
        )
        sse_lease = await acquire_sse_slot_or_503(
            tenant_id=current_user.tenant_name,
            user_id=current_user.user_id,
        )
        try:
            return create_sse_response(
                _manual_compression_stream(
                    compression_call_id=compression_call_id,
                    id=id,
                    conversation_id=conversation_id,
                    current_user=current_user,
                    background_job_id=background_job_id,
                    ownership=ownership,
                ),
                cancel_on_disconnect=False,
                sse_lease=sse_lease,
            )
        except BaseException:
            sse_lease.release()
            raise
    except asyncio.CancelledError as exc:
        if ownership is not None:
            await fail_manual_compression_job_best_effort(ownership, exc)
        raise
    except Exception as exc:
        if ownership is not None:
            await fail_manual_compression_job_best_effort(ownership, exc)
        raise


def _start_manual_compaction(
    *,
    conversation_id: str,
    agent,
    current_user: AuthenticatedPrincipal,
    memory_manager,
    message_dicts,
    resolved_model,
    background_job_id,
    ownership: BatchJobOwnership,
):
    async def _compute_compaction() -> ConversationCompressionResult:
        # Snapshot coverage before compaction so success can be judged on
        # checkpoint advancement, not summary-text string equality.
        prior_checkpoint = await ConversationService.get_memory_checkpoint(conversation_id)
        prior_covered_until_seq = (
            prior_checkpoint.get("covered_until_seq") if isinstance(prior_checkpoint, dict) else None
        )

        # The handoff is written by the conversation's model under the
        # root system prompt the user's turns send. A manual request runs
        # outside any turn, so it carries no tool selection. The stored
        # prompt is reused only under the memory access a turn of this
        # user and agent has now, resolved as a direct run resolves it.
        memory_policy = effective_memory_policy(
            agent.config.memory_policy,
            None,
            current_user,
            **await load_run_memory_capabilities(current_user.user_id, current_user),
        )
        stored_prompt = await load_latest_root_system_prompt(
            conversation_id,
            user_id=current_user.user_id,
            agent=agent,
            memory_policy=memory_policy,
            withdrawal_revision=await core_memory_withdrawal_revision(
                user_id=current_user.user_id, agent_id=agent._db_agent_id, policy=memory_policy
            ),
        )
        system_messages = [stored_prompt.system_message()] if stored_prompt is not None else []
        with runtime_model_policy_overlay_scope(
            capture_runtime_model_policy_overlay(current_user),
            principal=current_user,
        ):
            pruned = await memory_manager.compact_history(
                message_dicts,
                request=SummaryRequest(
                    model=resolved_model.model,
                    system_messages=system_messages,
                    prefix_tokens=await memory_manager.count_outbound_context_tokens(
                        system_messages, tools=None, model=resolved_model.model, replay_scope=None
                    ),
                ),
                conversation_id=conversation_id,
                persist_checkpoint=True,
                trigger_reason="manual",
            )
        checkpoint = await ConversationService.get_memory_checkpoint(conversation_id)
        result = conversation_compression_result(
            conversation_id=conversation_id,
            original_message_count=len(message_dicts),
            pruned=pruned,
            checkpoint=checkpoint if isinstance(checkpoint, dict) else None,
            prior_covered_until_seq=prior_covered_until_seq,
        )
        result["background_job_id"] = background_job_id
        result["background_job"] = manual_compression_job_payload(background_job_id)
        return result

    async def _run_compaction() -> ConversationCompressionResult:
        try:
            result = await run_with_processing_lease(_compute_compaction(), ownership)
            await finish_manual_compression_job(ownership, result)
            return result
        except asyncio.CancelledError as exc:
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await fail_manual_compression_job(ownership, exc)
            raise
        except Exception as exc:
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await fail_manual_compression_job(ownership, exc)
            raise

    compaction_task = fire_and_forget(
        _run_compaction(),
        description=f"manual conversation compression {conversation_id}",
    )
    return compaction_task


def _background_compaction_result(
    conversation_id: str, message_dicts, background_job_id
) -> ConversationCompressionResult:
    compaction_result: ConversationCompressionResult = {
        "conversation_id": conversation_id,
        "status": "running_background",
        "original_message_count": len(message_dicts),
        "compressed_message_count": None,
        "summary_created": False,
        "summary_text": None,
        "messages_dropped": None,
        "checkpoint_persisted": False,
        "checkpoint_covered_until_seq": None,
        "checkpoint_updated_at": None,
        "message": (
            "Chat history summarization is still running in the background. "
            "The compact summary will be used automatically once it is ready."
        ),
        "background_job_id": background_job_id,
        "background_job": manual_compression_job_payload(background_job_id),
    }
    return compaction_result


async def _manual_compression_stream(
    *,
    compression_call_id,
    id: str,
    conversation_id: str,
    current_user: AuthenticatedPrincipal,
    background_job_id,
    ownership: BatchJobOwnership,
):
    call_id = compression_call_id
    ctx = ExecutionContext(call_id=call_id)
    compaction_task: asyncio.Task[ConversationCompressionResult] | None = None
    pre_compaction_failure_recorded = False
    try:
        agent = await get_agent_by_id(id)

        yield Event.start(
            call_id=call_id,
            name="Compress Conversation",
            role="tool",
            input={"conversation_id": conversation_id},
            metadata=EventMetadata(
                icon="sparkles",
                display_name="Summarizing conversation",
                description="Compressing older messages while preserving recent context",
            ),
            seq=ctx.next_seq(),
        )

        message_dicts = await history_rebuilder.rebuild(
            conversation_id,
            parent_call_id=None,
        )
        for md in message_dicts:
            if hasattr(md.get("role"), "value"):
                md["role"] = md["role"].value  # type: ignore[index]

        yield Event.delta(
            call_id=call_id,
            content=f"Loaded {len(message_dicts)} messages from database...",
            seq=ctx.next_seq(),
        )

        # Use the cached manager owned by the runtime agent. Its
        # per-conversation locks and in-flight registry must also cover
        # manual compaction, otherwise a manual request can race a tool
        # turn and pay for a duplicate summary call.
        memory_manager = agent.memory_manager
        resolved_model = await resolve_tenant_model(
            current_user.tenant_name,
            agent.config.llm_config.get("model"),
            task="manual history compaction",
            principal=current_user,
            allow_fallback=True,
        )

        yield Event.delta(
            call_id=call_id,
            content=(
                "Summarizing older chat history. You can keep working; "
                "if this takes too long it will continue in the background."
            ),
            metadata=EventMetadata(content_type="text"),
            seq=ctx.next_seq(),
        )

        compaction_task = _start_manual_compaction(
            conversation_id=conversation_id,
            agent=agent,
            current_user=current_user,
            memory_manager=memory_manager,
            message_dicts=message_dicts,
            resolved_model=resolved_model,
            background_job_id=background_job_id,
            ownership=ownership,
        )

        deadline = asyncio.get_running_loop().time() + MANUAL_COMPRESSION_MAX_WAIT_SECONDS
        progress_count = 0
        compaction_result: ConversationCompressionResult | None = None
        while not compaction_task.done():
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            try:
                compaction_result = await asyncio.wait_for(
                    asyncio.shield(compaction_task),
                    timeout=min(MANUAL_COMPRESSION_PROGRESS_INTERVAL_SECONDS, remaining),
                )
            except asyncio.TimeoutError:
                progress_count += 1
                yield Event.delta(
                    call_id=call_id,
                    content={
                        "status": "running",
                        "message": "Still summarizing chat history...",
                        "elapsed_seconds": int(progress_count * MANUAL_COMPRESSION_PROGRESS_INTERVAL_SECONDS),
                    },
                    metadata=EventMetadata(content_type="json"),
                    seq=ctx.next_seq(),
                )

        if compaction_result is None and compaction_task.done():
            compaction_result = compaction_task.result()

        if compaction_result is None:
            compaction_result = _background_compaction_result(conversation_id, message_dicts, background_job_id)

        yield Event.delta(
            call_id=call_id,
            content=compaction_result,
            metadata=EventMetadata(content_type="json"),
            seq=ctx.next_seq(),
        )

        yield Event.end(
            call_id=call_id,
            result=compaction_result,
            metadata=EventMetadata(content_type="json"),
            seq=ctx.next_seq(),
        )

    except Exception as e:  # noqa: BLE001 — SSE generator must yield error event, not crash
        logger.error(
            "Error compressing conversation",
            event="conversation.compression.failed",
            data={"conversation_id": conversation_id, **exception_log_data(e)},
            exc_info=True,
        )
        if compaction_task is None:
            await fail_manual_compression_job_best_effort(ownership, e)
            pre_compaction_failure_recorded = True
        yield Event.error(
            call_id=call_id,
            error_message=redact_text(str(e)),
            error_type=redact_text(type(e).__name__, max_chars=256),
            seq=ctx.next_seq(),
        )
    finally:
        if compaction_task is None and not pre_compaction_failure_recorded:
            await fail_manual_compression_job_best_effort(
                ownership,
                RuntimeError("Chat history summarization stream closed before background work started"),
            )
