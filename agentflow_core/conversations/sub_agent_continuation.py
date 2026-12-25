"""Start the next ordinary turn of an idle delegated conversation."""

from dataclasses import dataclass
from hashlib import sha256
import json
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core import conversation_part_store
from agentflow_core.batch.job_store import create_job_in_session, is_running_async_job_status, public_async_job_status
from agentflow_core.context.tool_context import get_tool_approval_policy
from agentflow_core.conversation_part_store import ConversationPartStore
from agentflow_core.conversations.history_rebuilder import rebuild
from agentflow_core.database import conversation_part_queries
from agentflow_core.database.base import ConversationPartData
from agentflow_core.database.connection import get_database
from agentflow_core.database.conversation_part_read_store import ConversationPartReadStore
from agentflow_core.database.job_control.job_identity import sub_agent_async_job_id
from agentflow_core.execution.model_policy_snapshot import RuntimeModelPolicyOverlay
from agentflow_core.execution.runtime_budget_snapshot import capture_current_runtime_budget_context_payload
from agentflow_core.execution.runtime_context import RuntimeContext, ToolRuntimeContext
from agentflow_core.execution.runtime_scope_snapshot import RuntimeScopeSnapshot
from agentflow_core.execution_contract import (
    build_execution_part_id,
)
from agentflow_core.job_admission import JobMetadata
from agentflow_core.utils.datetime_utils import as_utc_aware, utc_now_aware


@dataclass(frozen=True)
class SubAgentJob:
    """A background sub-agent job the caller is authorized to act on."""

    task_id: str
    raw_status: str
    job: dict[str, Any]
    conversation_id: str
    tool_call_id: str
    tool_name: str
    root_call_id: str | None
    config: dict[str, Any]
    model_policy_overlay: RuntimeModelPolicyOverlay | None
    has_model_policy_overlay: bool
    runtime_scope_snapshot: RuntimeScopeSnapshot | None
    has_runtime_scope_snapshot: bool

    @property
    def status(self) -> str:
        return public_async_job_status(self.raw_status)

    @property
    def is_running(self) -> bool:
        return is_running_async_job_status(self.raw_status)

    @property
    def conversation_task_id(self) -> str:
        return self.config.get("delegation_task_id", self.task_id)


async def continue_sub_agent(
    job: SubAgentJob,
    *,
    session: AsyncSession,
    message: str,
    runtime: ToolRuntimeContext,
    input_part: ConversationPartData | None = None,
) -> ConversationPartData:
    """Preserve the prior terminal attempt; atomically enqueue a fresh, bounded run.

    The caller resolved ``job`` as owned by this agent and conversation, and it is
    finished accepting input, completed or failed. One deterministic
    successor per attempt prevents competing parent messages from launching
    duplicate paid work. The original task remains the conversation's stable address.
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
    previous_request = await ConversationPartReadStore(db).get_conversation_part(
        build_execution_part_id(conversation_id, previous_call_id)
    )
    if previous_request is None or not isinstance(previous_request.input_data, dict):
        raise ValueError("Background sub-agent execution request arguments are missing")
    tool_args = dict(previous_request.input_data)
    # Retain approved handoff controls, but run the new message as ordinary input.
    # The original assignment is already in history and must not be replayed.
    started_at = utc_now_aware()
    # The successor is its own background run: tools such as message_parent act on its job, not the predecessor's.
    request_context = RuntimeContext.from_payload(config["request_context"])
    request_context.background_task_id = task_id
    resumed_config = {
        **config,
        "input_closed": False,
        "request_context": request_context.to_payload(),
        "tool_call_id": call_id,
        "parent_call_id": parent_call_id,
        "root_call_id": runtime.execution.root_call_id,
        "message_id": input_part.id if input_part is not None else f"dq_{call_id}",
        "raw_args": json.dumps(tool_args),
        "scoped_history": history,
        "continued_from_task_id": previous_task_id,
        "delegation_task_id": job.conversation_task_id,
        "continuation_message": message,
        "continuation_approval_policy": get_tool_approval_policy(config["tool_name"]),
        "skip_initial_pending_injection_check": False,
        "user_turn_started_at": started_at.isoformat(),
    }
    seq = await ConversationPartStore(db).reserve_conversation_part_seq_block(
        conversation_id, conversation_part_store.DEFAULT_SEQ_BLOCK_SIZE, session=session
    )
    # The request and the delegated message take the block's first two seqs; the run owns the rest.
    resumed_config["initial_seq"] = seq + 2
    resumed_config["seq_block_end"] = seq + conversation_part_store.DEFAULT_SEQ_BLOCK_SIZE
    next_input = (
        input_part.model_copy(update={"parent_call_id": call_id, "root_call_id": runtime.execution.root_call_id})
        if input_part is not None
        else ConversationPartData(
            id=f"dq_{call_id}",
            conversation_id=conversation_id,
            parent_call_id=call_id,
            root_call_id=runtime.execution.root_call_id,
            part_type="user",
            content=message,
            extra_metadata={
                "message_kind": "parent_agent_message",
            },
            seq=seq + 1,
            started_at=as_utc_aware(started_at),
        )
    )
    existing = await create_job_in_session(
        session,
        job_id=task_id,
        user_id=runtime.identity.user_id,
        items=[{"tool_call_id": call_id, "tool_name": config["tool_name"], "input": tool_args}],
        conversation_input=next_input,
        metadata=JobMetadata(
            operation="sub_agent_async",
            config=resumed_config,
            budget_context=capture_current_runtime_budget_context_payload(),
            model_policy_overlay=job.model_policy_overlay,
            runtime_scope_snapshot=job.runtime_scope_snapshot,
        ),
    )
    if existing is not None:
        raise RuntimeError("A child turn exists without its current-attempt pointer")
    await session.execute(
        sa.text(
            "UPDATE batch_jobs SET metadata = jsonb_set(metadata, '{config,current_task_id}', "
            "to_jsonb(CAST(:current_task_id AS text))) WHERE id = :task_id"
        ),
        {"current_task_id": task_id, "task_id": job.conversation_task_id},
    )
    # This is the server's admission of the next conversation input, not model-generated output.
    # Ownership, recipient state and the stable address are locked by ordinary message admission above.
    await conversation_part_queries.insert_conversation_part_in_session(
        session,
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
            started_at=as_utc_aware(started_at),
            extra_metadata={"continued_from_task_id": previous_task_id},
        ),
        commit=False,
    )
    return await ConversationPartStore(db).create_conversation_part(next_input, session=session)
