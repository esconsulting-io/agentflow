"""Start one explicit successor to a finished background sub-agent attempt."""

from hashlib import sha256
import json
from typing import Any

from framework.agents.history_rebuilder import rebuild
from framework.batch.job_store import JobMetadata, create_job_in_session, sub_agent_async_job_id
from framework.context.tool_context import get_tool_approval_policy
from framework.database.base import ConversationPartData
from framework.database.connection import get_database
from framework.exceptions import ToolError
from framework.services.conversation_service import ConversationService
from framework.services.execution_contract import build_execution_response_part_id
from framework.tools.runtime_context import ToolRuntimeContext
from framework.utils.datetime_utils import as_utc_naive, utc_now_aware


async def continue_sub_agent(
    *,
    job: dict[str, Any],
    config: dict[str, Any],
    message: str,
    runtime: ToolRuntimeContext,
    continue_after_reply: bool,
) -> dict[str, Any]:
    """Preserve the prior terminal attempt; atomically enqueue a fresh, bounded run.

    The caller validates tenant/user/parent ownership before entering here. One
    deterministic successor per attempt prevents competing parent messages from
    launching duplicate paid work. Later messages must use the returned task id.
    """
    db = await get_database()
    conversation_id = config["conversation_id"]
    previous_call_id = config["tool_call_id"]
    previous_task_id = job["id"]
    if job["status"] != "completed":
        response = await db.get_conversation_part(build_execution_response_part_id(previous_call_id))
        if (
            job["status"] != "failed"
            or response is None
            or response.extra_metadata.get("terminal_outcome") != "incomplete"
        ):
            raise ToolError(f"Cannot continue sub-agent: task is already {job['status']}.")
    parent_call_id = runtime.execution.parent_call_id
    if not parent_call_id:
        raise ToolError("Continuing a sub-agent requires an executing parent agent.")
    call_id = f"continue_{sha256(previous_task_id.encode()).hexdigest()[:32]}"
    task_id = sub_agent_async_job_id(call_id)
    # Keep only this attempt's scope, appended to the history it inherited. This
    # avoids borrowing another concurrent instance of the same sub-agent type.
    saved_history = config["scoped_history"]
    if not isinstance(saved_history, list):
        raise ToolError("Cannot continue sub-agent: saved history must be a list.")
    history = list(saved_history)
    history.extend(await rebuild(conversation_id, parent_call_id=previous_call_id))
    previous_request = await db.get_conversation_part(previous_call_id)
    if previous_request is None or not isinstance(previous_request.input_data, dict):
        raise ToolError("Cannot continue sub-agent: saved execution request arguments are missing.")
    tool_args = dict(previous_request.input_data)
    # Keep the handoff schema intact. The follow-up uses the same first-turn
    # injection path as messages sent while the child is already running.
    started_at = utc_now_aware()
    resumed_config = {
        **config,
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
        resumed_config["initial_seq"] = seq + 2
        existing = await create_job_in_session(
            session,
            job_id=task_id,
            user_id=runtime.identity.user_id,
            items=[{"tool_call_id": call_id, "tool_name": config["tool_name"], "input": tool_args}],
            metadata=JobMetadata(
                operation="sub_agent_async", config=resumed_config, tenant_id=runtime.identity.tenant_id
            ),
        )
        if existing is not None:
            raise ToolError(
                f"This attempt already has a continuation. Send your message to task_id={task_id}.",
                details={"task_id": task_id, "sent": False},
            )
        await db.create_conversation_part(
            ConversationPartData(
                id=call_id,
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
    return {
        "sent": True,
        "task_id": task_id,
        "call_id": call_id,
        "continued_from_task_id": previous_task_id,
        "status": "queued",
        "delivery": "continuation_queued",
        "queued_seq": seq,
        "note": (
            "Continuation queued with saved history and a fresh turn budget. Use this task_id for further messages."
        ),
    }
