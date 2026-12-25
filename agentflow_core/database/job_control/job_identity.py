"""Job identifiers and internal wake operations."""

from __future__ import annotations

from agentflow_core.execution_contract import (
    build_execution_part_id,
)

SUBTREE_CANCELLATION_OPERATION = "subtree_cancellation"


BACKGROUND_FOLLOW_UP_OPERATION = "background_completion_follow_up"


_INTERNAL_WAKE_OPERATIONS = frozenset(
    {
        BACKGROUND_FOLLOW_UP_OPERATION,
        "child_message_wake",
        "agent_message_wake",
        SUBTREE_CANCELLATION_OPERATION,
        "goal_progress_follow_up",
        "goal_check_now",
        "goal_continuation_follow_up",
        "goal_start_follow_up",
        "artifact_action_follow_up",
        "goal_progress_after_artifact_action",
        "question_answer_follow_up",
        "integration_connected_follow_up",
        "agent_lab_lane",
        "foreground_approval",
        "foreground_continuation",
        "goal_wait_setup",
    }
)


def is_internal_wake_operation(operation: object) -> bool:
    return isinstance(operation, str) and operation in _INTERNAL_WAKE_OPERATIONS


SUB_AGENT_ASYNC_JOB_ID_PREFIX = "sub_agent"


TOOL_ASYNC_JOB_ID_PREFIX = "tool"


def async_job_id(job_id_prefix: str, conversation_id: str, tool_call_id: str) -> str:
    """Compose the deterministic background job id for a non-blocking dispatch.

    The job id is the dispatch role prefix plus the call's request-row id, so the dispatcher, the resume path, root
    cancellation, and a running child (which knows its conversation and its own ``call_id``) all resolve the same row
    without a lookup table. Providers repeat tool-call ids across conversations, so the id is scoped by conversation
    exactly like ``build_execution_part_id``. It is also the job's cancellation-registry handle.
    """
    return f"{job_id_prefix}_{build_execution_part_id(conversation_id, tool_call_id)}"


def sub_agent_async_job_id(conversation_id: str, tool_call_id: str) -> str:
    """Resolve a running sub-agent's own background job id from its conversation and call id."""
    return async_job_id(SUB_AGENT_ASYNC_JOB_ID_PREFIX, conversation_id, tool_call_id)


def background_job_id(conversation_id: str | None, job_id_prefix: str, tool_call_id: str) -> str:
    """A background job and its execution rows belong to one conversation, so dispatch without one fails."""
    if not conversation_id:
        raise ValueError(f"Non-blocking dispatch of tool call {tool_call_id!r} requires a conversation.")
    return async_job_id(job_id_prefix, conversation_id, tool_call_id)
