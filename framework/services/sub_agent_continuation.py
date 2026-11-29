"""Start one explicit successor to a finished background sub-agent attempt."""

from dataclasses import dataclass
from hashlib import sha256
import json

from framework.agents.history_rebuilder import rebuild
from framework.batch.job_store import JobMetadata, create_job_in_session, sub_agent_async_job_id
from framework.context.tool_context import get_tool_approval_policy
from framework.database.base import ConversationPartData
from framework.database.connection import get_database
from framework.execution.runtime_budget_snapshot import capture_current_runtime_budget_context_payload
from framework.execution.runtime_context import RuntimeContext
from framework.services.conversation_service import ConversationService
from framework.services.execution_contract import (
    TERMINAL_OUTCOME_INCOMPLETE,
    build_execution_part_id,
    build_execution_response_part_id,
)
from framework.services.sub_agent_messaging_service import (
    TASK_NOT_RUNNING,
    SubAgentJob,
    raise_task_error,
)
from framework.tools.runtime_context import ToolRuntimeContext
from framework.utils.datetime_utils import as_utc_naive, utc_now_aware


@dataclass(frozen=True)
class ContinuedAttempt:
    """The queued successor: its task, its request call scope and the seq of the parent message it starts from."""

    task_id: str
    call_id: str
    message_seq: int


async def finished_attempt_is_incomplete(job: SubAgentJob) -> bool:
    """A failed attempt that exhausted its execution budget, as its execution response records."""
    if job.raw_status != "failed":
        return False
    db = await get_database()
    response = await db.get_conversation_part(
        build_execution_response_part_id(build_execution_part_id(job.conversation_id, job.tool_call_id))
    )
    return response is not None and response.extra_metadata.get("terminal_outcome") == TERMINAL_OUTCOME_INCOMPLETE


async def continue_sub_agent(
    job: SubAgentJob,
    *,
    message: str,
    runtime: ToolRuntimeContext,
    continue_after_reply: bool,
    tool_name: str,
) -> ContinuedAttempt:
    """Preserve the prior terminal attempt; atomically enqueue a fresh, bounded run.

    The caller resolved ``job`` as owned by this agent and conversation, and it is
    completed or an incomplete (budget-exhausted) failure. One deterministic
    successor per attempt prevents competing parent messages from launching
    duplicate paid work. Later messages must use the returned task id.
    """
    db = await get_database()
    config = job.config
    if not job.has_model_policy_overlay:
        raise ValueError("Cannot continue a legacy sub-agent job without its model-policy projection")
    if not job.has_runtime_scope_snapshot:
        raise ValueError("Cannot continue a legacy sub-agent job without its runtime-scope snapshot")
    conversation_id = job.conversation_id
    previous_call_id = job.tool_call_id
    previous_task_id = job.task_id
    parent_call_id = runtime.execution.parent_call_id
    if not parent_call_id:
        raise ValueError("Continuing a sub-agent requires an executing parent agent")
    call_id = f"continue_{sha256(previous_task_id.encode()).hexdigest()[:32]}"
    task_id = sub_agent_async_job_id(conversation_id, call_id)
    # Keep only this attempt's scope, appended to the history it inherited. This
    # avoids borrowing another concurrent instance of the same sub-agent type.
    saved_history = config["scoped_history"]
    if not isinstance(saved_history, list):
        raise ValueError("Background sub-agent saved history must be a list")
    history = list(saved_history)
    history.extend(await rebuild(conversation_id, parent_call_id=previous_call_id))
    previous_request = await db.get_conversation_part(build_execution_part_id(conversation_id, previous_call_id))
    if previous_request is None or not isinstance(previous_request.input_data, dict):
        raise ValueError("Background sub-agent execution request arguments are missing")
    tool_args = dict(previous_request.input_data)
    # Keep the handoff schema intact. The follow-up uses the same first-turn
    # injection path as messages sent while the child is already running.
    started_at = utc_now_aware()
    # The successor is its own background run: tools such as message_parent act on its job, not the predecessor's.
    request_context = RuntimeContext.from_payload(config["request_context"])
    request_context.background_task_id = task_id
    resumed_config = {
        **config,
        "request_context": request_context.to_payload(),
        "tool_call_id": call_id,
        "parent_call_id": parent_call_id,
        "root_call_id": runtime.execution.root_call_id,
        "message_id": runtime.conversation.message_id,
        "raw_args": json.dumps(tool_args),
        "scoped_history": history,
        "continued_from_task_id": previous_task_id,
        "continuation_approval_policy": get_tool_approval_policy(config["tool_name"]),
        "skip_initial_pending_injection_check": False,
        "user_turn_started_at": started_at.isoformat(),
    }
    async with db.async_session_factory() as session, session.begin():
        seq = await db.reserve_conversation_part_seq_block(
            conversation_id, ConversationService.DEFAULT_SEQ_BLOCK_SIZE, session=session
        )
        # The request and the delegated message take the block's first two seqs; the run owns the rest.
        resumed_config["initial_seq"] = seq + 2
        resumed_config["seq_block_end"] = seq + ConversationService.DEFAULT_SEQ_BLOCK_SIZE
        existing = await create_job_in_session(
            session,
            job_id=task_id,
            user_id=runtime.identity.user_id,
            items=[{"tool_call_id": call_id, "tool_name": config["tool_name"], "input": tool_args}],
            metadata=JobMetadata(
                operation="sub_agent_async",
                config=resumed_config,
                tenant_id=runtime.identity.tenant_id,
                budget_context=capture_current_runtime_budget_context_payload(),
                model_policy_overlay=job.model_policy_overlay,
                runtime_scope_snapshot=job.runtime_scope_snapshot,
            ),
        )
        if existing is not None:
            raise_task_error(
                tool_name,
                TASK_NOT_RUNNING,
                f"This attempt already has a continuation; nothing was sent. Send your message to task_id={task_id}.",
                task_id=previous_task_id,
                details={"status": job.status, "continuation_task_id": task_id},
            )
        await db.create_conversation_part(
            ConversationPartData(
                id=build_execution_part_id(conversation_id, call_id),
                call_id=call_id,
                conversation_id=conversation_id,
                parent_call_id=parent_call_id,
                root_call_id=runtime.execution.root_call_id,
                part_type="sub_agent_request",
                tool_name=config["tool_name"],
                input_data=tool_args,
                display_metadata=previous_request.display_metadata,
                seq=seq,
                status="queued",
                started_at=as_utc_naive(started_at),
                extra_metadata={"continued_from_task_id": previous_task_id},
            ),
            session=session,
        )
        await db.create_conversation_part(
            ConversationPartData(
                id=f"dq_{call_id}",
                conversation_id=conversation_id,
                parent_call_id=call_id,
                root_call_id=runtime.execution.root_call_id,
                part_type="user",
                content=message,
                extra_metadata={
                    "injected": True,
                    "message_kind": "parent_agent_message",
                    "continue_after_reply": continue_after_reply,
                },
                seq=seq + 1,
                started_at=as_utc_naive(started_at),
            ),
            session=session,
        )
    return ContinuedAttempt(task_id=task_id, call_id=call_id, message_seq=seq + 1)
