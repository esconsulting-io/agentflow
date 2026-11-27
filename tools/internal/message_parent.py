"""``message_parent``: a background sub-agent messages the parent agent that dispatched it.

The tool is background-only (``requires_background_run``): it is offered only
in the background delegated run whose own job it acts on. Persistence, the
budgets, the outbox wake and the reply wait live in
``framework/services/sub_agent_messaging_service.py``.
"""

from typing import Any

from framework import ToolRuntimeContext, tool
from framework.artifacts import ProgressPhrase
from framework.services.sub_agent_messaging_service import (
    MESSAGE_WAIT_DEFAULT_SECONDS,
    MISSING_CONTEXT,
    TASK_NOT_RUNNING,
    AgentMessage,
    MessageMode,
    SendAndWaitTimeout,
    deliver_to_parent,
    load_own_background_job,
    raise_task_error,
)


@tool(
    concurrency="coordination",
    label="Message Parent Agent",
    requires_background_run=True,
    progress_updates=(
        ProgressPhrase(phase="messaging", status="Messaging the parent agent..."),
        ProgressPhrase(phase="waiting", status="Waiting for the parent agent to reply..."),
    ),
    tags=["sub_agent", "background", "capability"],
    group="Agent Capabilities",
    icon="chat_bubble_left_right",
    description=(
        "Send a message from this background sub-agent to the parent agent that dispatched you. Each message "
        "wakes the parent for a turn, which costs a parent model call; at most 12 per task (past that it "
        "returns sent: false). mode='send' (default) returns at once with {sent, task_id, mode, note}: use it "
        "for an interim finding the parent needs now. mode='send_and_wait' blocks up to timeout_seconds "
        "(default 60, max 240) for the parent's reply and returns {sent, task_id, mode, reply_ready, reply: "
        "{content} | null, no_reply_reason (parent_ran_no_reply|wake_not_observed|task_cancelled), note}: use "
        "it only when you cannot continue without a decision. You cannot ask the user directly from a "
        "background run; if the user must decide, ask the parent, which can ask the user. Put your results in "
        "your final answer, not here. Errors: NOT_BACKGROUND_SUB_AGENT, TASK_NOT_RUNNING."
    ),
)
async def message_parent(
    message: AgentMessage,
    mode: MessageMode = "send",
    timeout_seconds: SendAndWaitTimeout = None,
    *,
    runtime: ToolRuntimeContext,
) -> dict[str, Any]:
    """
    Send a message from a running non-blocking sub-agent to its parent agent.

    The message is persisted in this sub-agent's own conversation scope (so it
    renders inside this task's container transcript) and a hidden root-agent
    follow-up turn wakes the parent so it can read and respond. The parent
    replies via message_sub_agent, which this sub-agent picks up at its next
    turn boundary.

    Args:
        message: The finding or question for the parent (1-4,000 chars); for a question, say what you need decided.
        mode: "send" wakes the parent and returns at once; "send_and_wait" blocks until the parent replies.
        timeout_seconds: Seconds mode="send_and_wait" waits for the reply (default 60, max 240).
    """
    job = await load_own_background_job(runtime, tool_name="message_parent")
    if not job.is_running:
        raise_task_error(
            "message_parent",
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
            "message_parent",
            MISSING_CONTEXT,
            "message_parent requires an authenticated user, agent and conversation.",
            task_id=job.task_id,
        )
    return await deliver_to_parent(
        job,
        message=message,
        mode=mode,
        timeout_seconds=timeout_seconds if timeout_seconds is not None else MESSAGE_WAIT_DEFAULT_SECONDS,
        tenant_id=tenant_id,
        user_id=user_id,
        consumed_seqs=runtime.consumed_seqs,
        knowledge_base_scope=runtime.resources.knowledge_base_scope,
    )
