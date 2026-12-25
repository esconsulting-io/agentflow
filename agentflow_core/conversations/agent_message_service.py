"""Deliver parent and delegated task messages through their existing conversation addresses."""

from __future__ import annotations

from typing import TYPE_CHECKING

import sqlalchemy as sa

from agentflow_core.batch.subtree_cancellation import (
    require_background_source_not_stopped,
)
from agentflow_core.conversations.agent_reply_service import await_delegated_reply
from agentflow_core.conversations.sub_agent_continuation import continue_sub_agent
from agentflow_core.conversations.sub_agent_messaging_service import (
    MISSING_CONTEXT,
    TASK_NOT_RUNNING,
    delegated_conversation_is_stopped,
    deliver_to_parent,
    deliver_to_sub_agent,
    load_own_background_job,
    load_owned_sub_agent_job,
    raise_task_error,
    require_runtime_scope,
)
from agentflow_core.database.base import ConversationPartData
from agentflow_core.database.connection import tenant_write_scope
from agentflow_core.database.conversation_stream_notifications import notify_conversation_stream_changed
from agentflow_core.database.migration_models import BatchJob, ConversationPart
from agentflow_core.evals.reference import eval_environment_now
from agentflow_core.execution.runtime_context import ToolRuntimeContext
from agentflow_core.utils.json_types import JsonObject
from agentflow_core.utils.validation import require_trimmed_str

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


async def send_parent_message(*, message: str, runtime: ToolRuntimeContext, tool_name: str) -> JsonObject:
    """Deliver to this invocation's actual parent, retaining both wake budgets."""
    job = await load_own_background_job(runtime, tool_name=tool_name)
    if not job.is_running:
        raise_task_error(
            tool_name,
            TASK_NOT_RUNNING,
            f"This task is already {job.status}; the parent was not messaged. Put anything the parent needs in "
            "your final answer.",
            task_id=job.task_id,
            details={"status": job.status},
        )
    tenant_id = runtime.identity.tenant_id
    user_id = runtime.identity.user_id
    if not tenant_id or not user_id:
        raise_task_error(
            tool_name,
            MISSING_CONTEXT,
            f"{tool_name} requires an authenticated user, agent and conversation.",
            task_id=job.task_id,
        )
    receipt = await deliver_to_parent(
        job,
        message=message,
        tenant_id=tenant_id,
        user_id=user_id,
        observed_seqs=runtime.observed_seqs,
        knowledge_base_scope=runtime.resources.knowledge_base_scope,
    )
    return dict(receipt)


async def send_task_message(
    *,
    task_id: str,
    message: str,
    runtime: ToolRuntimeContext,
    tool_name: str,
    blocking: bool = False,
    input_part: ConversationPartData | None = None,
    session: AsyncSession | None = None,
) -> JsonObject:
    """Deliver to an owned delegated task, continuing a finished attempt through its existing contract.

    A caller-provided ``session`` joins the caller's open transaction: the message commits with the caller, which
    then notifies the conversation stream. A joined call cannot block for the reply, because the receiving agent
    cannot see the message until the caller commits.
    """
    if session is not None and blocking:
        raise ValueError("A blocking task message cannot join a caller's uncommitted transaction")
    scope = require_runtime_scope(runtime, tool_name)
    if input_part is not None and (
        input_part.part_type != "user"
        or input_part.conversation_id != scope.conversation_id
        or input_part.content != message
    ):
        raise ValueError("Conversation input does not match its message and recipient conversation")
    hint = await load_owned_sub_agent_job(task_id, runtime, tool_name=tool_name, session=session)

    async with tenant_write_scope(session) as write_session:
        await require_background_source_not_stopped(
            write_session,
            conversation_id=hint.conversation_id,
            root_call_id=hint.root_call_id,
            user_id=scope.user_id,
        )
        # Serialize admission on the durable conversation address, then lock its current attempt.
        # A second message joins the queued/running turn instead of losing a continuation race.
        await write_session.execute(
            sa.select(BatchJob.id)
            .where(
                BatchJob.id == hint.conversation_task_id,
            )
            .with_for_update()
        )
        job = await load_owned_sub_agent_job(
            hint.conversation_task_id,
            runtime,
            tool_name=tool_name,
            session=write_session,
            for_update=True,
        )
        if await delegated_conversation_is_stopped(write_session, job.conversation_task_id, scope):
            raise_task_error(
                tool_name, TASK_NOT_RUNNING, "This conversation was stopped; nothing was sent.", task_id=task_id
            )
        if input_part is not None:
            existing = (
                await write_session.execute(
                    sa.select(ConversationPart.parent_call_id, ConversationPart.content).where(
                        ConversationPart.id == input_part.id, ConversationPart.conversation_id == job.conversation_id
                    )
                )
            ).one_or_none()
            if existing is not None:
                recipient_matches = await write_session.scalar(
                    sa.select(
                        sa.exists().where(
                            BatchJob.created_by_user_id == scope.user_id,
                            BatchJob.operation == "sub_agent_async",
                            BatchJob.job_metadata["config"]["conversation_id"].astext == job.conversation_id,
                            BatchJob.job_metadata["config"]["tool_call_id"].astext == existing.parent_call_id,
                            sa.func.coalesce(BatchJob.job_metadata["config"]["delegation_task_id"].astext, BatchJob.id)
                            == job.conversation_task_id,
                        )
                    )
                )
                if existing.content != message or not recipient_matches:
                    raise ValueError("Conversation input conflicts with its durable identity")
                return {"sent": True, "task_id": job.conversation_task_id, "status": job.status}
        if job.raw_status in {"completed", "failed"} or (job.is_running and job.config.get("input_closed") is True):
            part = await continue_sub_agent(
                job, message=message, runtime=runtime, session=write_session, input_part=input_part
            )
            receipt = {
                "sent": True,
                "task_id": job.conversation_task_id,
                "status": "queued",
                "note": (
                    "Message queued as the next turn in the child's existing conversation. Keep using this task_id."
                ),
            }
        elif job.is_running:
            part = await deliver_to_sub_agent(
                job,
                message=message,
                runtime=runtime,
                session=write_session,
                started_at=eval_environment_now(runtime.client.eval_environment),
                input_part=input_part,
            )
            receipt = {
                "sent": True,
                "task_id": job.conversation_task_id,
                "status": job.status,
                "note": "Message saved; the agent reads it at its next turn boundary.",
            }
        else:
            raise_task_error(
                tool_name,
                TASK_NOT_RUNNING,
                f"The task is already {job.status}; nothing was sent. It was stopped; do not resend.",
                task_id=task_id,
                details={"status": job.status},
            )
        accepting_call_id = require_trimmed_str(part.parent_call_id, "receiving agent call")
    runtime.observed_seqs.append(part.seq)
    if session is not None:
        return {**receipt, "task_id": job.conversation_task_id}
    await notify_conversation_stream_changed(job.conversation_id)
    if blocking:
        response = await await_delegated_reply(
            conversation_id=job.conversation_id,
            call_id=accepting_call_id,
            tool_name=tool_name,
            runtime=runtime,
        )
        return {**response, "task_id": job.conversation_task_id}
    return {**receipt, "task_id": job.conversation_task_id}
