"""Start root-agent work after a user creates a conversation goal."""

from __future__ import annotations

import hashlib
from typing import Any

from framework.database.base import ConversationRunData
from framework.execution.runtime_context import RuntimeContext
from framework.goals.models import GoalSnapshot
from framework.goals.turn_context import add_goal_prompt_blocks, goal_action_instruction_lines
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text, redact_value
from framework.services.agent_chat_runtime import finish_conversation_run_best_effort, start_conversation_run
from framework.services.agent_follow_up_service import trigger_agent_follow_up
from framework.services.conversation_service import ConversationService
from framework.services.goal_checkpoint_controller import checkpoint_active_goal_after_completed_run
from framework.services.goal_progress_follow_up import run_goal_progress_follow_up
from framework.services.goal_service import GoalCheckpoint, GoalService

logger = get_logger()

_TRIGGER_TYPE = "goal_started"
_TRIGGER_DISPLAY = "Goal started"
_CALL_ID_PREFIX = "goal_start"
_FAILURE_ACTOR_ID = "goal_start_follow_up"
_FAILURE_STATUS_MESSAGE = (
    "I couldn't start working on this goal automatically. Send a message in the conversation to continue."
)


async def create_goal_start_follow_up_run(
    *,
    snapshot: GoalSnapshot,
    user_id: str | None,
    agent_id: str,
) -> ConversationRunData:
    """Create the active run row the UI uses to track goal-start work."""
    root_call_id = goal_start_follow_up_call_id(snapshot.goal.id)
    existing = await ConversationService.get_run_by_root_call_id(root_call_id)
    if existing is not None:
        return existing

    run_id = await start_conversation_run(
        conversation_id=snapshot.goal.conversation_id,
        message_id=goal_start_follow_up_part_id(snapshot.goal.id),
        root_call_id=root_call_id,
        user_id=user_id,
        agent_id=agent_id,
        stream=False,
        origin_type=_TRIGGER_TYPE,
    )
    run = await ConversationService.get_run(run_id)
    if run is None:
        raise RuntimeError(f"Goal start conversation run disappeared after creation: {run_id}")
    return run


async def run_goal_start_follow_up(
    snapshot: GoalSnapshot,
    *,
    conversation_run_id: str | None = None,
    root_call_id: str | None = None,
) -> GoalSnapshot | None:
    """Run the root agent from a hidden seed after a goal is created."""
    root_call_id = root_call_id or goal_start_follow_up_call_id(snapshot.goal.id)
    request_context = RuntimeContext()
    add_goal_prompt_blocks(request_context, snapshot=snapshot)

    try:
        follow_up = await trigger_agent_follow_up(
            conversation_id=snapshot.goal.conversation_id,
            prompt=goal_start_follow_up_prompt(snapshot),
            seed_part_id=goal_start_follow_up_part_id(snapshot.goal.id),
            trigger_type=_TRIGGER_TYPE,
            trigger_display=_TRIGGER_DISPLAY,
            call_id_prefix=_CALL_ID_PREFIX,
            root_call_id=root_call_id,
            extra_metadata={"goal_id": snapshot.goal.id},
            run_on_duplicate_seed=True,
            run_kwargs={"request_context": request_context},
            conversation_run_id=conversation_run_id,
        )
    except Exception as exc:  # noqa: BLE001 - goal startup failures should become visible goal state
        error = _error_payload_from_exception(exc)
        await finish_conversation_run_best_effort(
            run_id=conversation_run_id,
            status="failed",
            error_info=error,
        )
        return await _record_follow_up_failure(snapshot, error)
    if follow_up.failed:
        await finish_conversation_run_best_effort(
            run_id=conversation_run_id,
            status="failed",
            error_info=follow_up.error,
        )
        return await _record_follow_up_failure(snapshot, follow_up.error)
    if follow_up.skipped:
        await finish_conversation_run_best_effort(run_id=conversation_run_id, status="completed")
        return await _record_follow_up_failure(
            snapshot,
            {
                "error_type": "FollowUpSkipped",
                "error_message": "Goal start follow-up skipped before the agent produced a response.",
            },
        )
    if follow_up.root_call_id is None:
        error = {
            "error_type": "MissingRootCallId",
            "error_message": "Goal start follow-up did not produce a root call id.",
        }
        await finish_conversation_run_best_effort(
            run_id=conversation_run_id,
            status="failed",
            error_info=error,
        )
        return await _record_follow_up_failure(
            snapshot,
            error,
        )
    await finish_conversation_run_best_effort(run_id=conversation_run_id, status="completed")
    checkpoint = await checkpoint_active_goal_after_completed_run(
        conversation_id=snapshot.goal.conversation_id,
        root_call_id=follow_up.root_call_id,
        goal_id=snapshot.goal.id,
        expected_goal_version=snapshot.goal.version,
    )
    if checkpoint is not None and checkpoint.goal.status == "in_progress":
        return await run_goal_progress_follow_up(checkpoint)
    return checkpoint


def goal_start_follow_up_call_id(goal_id: str) -> str:
    digest = hashlib.sha256(goal_id.encode()).hexdigest()
    return f"goal_start_{digest[:32]}"


def goal_start_follow_up_part_id(goal_id: str) -> str:
    digest = hashlib.sha256(goal_id.encode()).hexdigest()
    return f"msg_goalstart_{digest[:32]}"


def goal_start_follow_up_prompt(snapshot: GoalSnapshot) -> str:
    criteria = sorted(snapshot.criteria, key=lambda item: (item.ordinal, item.id))
    criteria_lines = [f"- {criterion.title}" for criterion in criteria] or ["- No explicit criteria were provided."]
    return "\n".join(
        [
            "The user just started a new goal for this conversation.",
            "",
            "Begin working toward it now when the next useful step is immediately possible. A useful step can be a "
            "durable workflow-backed wait or delay when tactful timing, another person's response, or an external "
            "system state is the real blocker. If the goal requires information, approval, review, or an external "
            "wait before progress can continue, ask for or request that next step instead of simulating it.",
            "",
            f"Objective: {snapshot.goal.objective}",
            "",
            "Acceptance criteria:",
            *criteria_lines,
            "",
            "Goal-mode rules:",
            *[f"- {line}" for line in goal_action_instruction_lines()],
            "",
            "Reply with the first concrete progress update, result, question, or next action for this goal.",
        ]
    )


async def _record_follow_up_failure(snapshot: GoalSnapshot, error: dict[str, Any] | None) -> GoalSnapshot | None:
    try:
        return await GoalService.record_checkpoint(
            snapshot.goal.id,
            GoalCheckpoint(
                expected_version=snapshot.goal.version,
                outcome="block",
                actor_type="system",
                actor_id=_FAILURE_ACTOR_ID,
                summary="Goal start follow-up failed.",
                status_message=_FAILURE_STATUS_MESSAGE,
                idempotency_key=f"goal_start_failure:{snapshot.goal.id}",
                metadata={"error": redact_value(error or {})},
            ),
        )
    except Exception as exc:  # noqa: BLE001 - preserve the original follow-up failure as the primary signal
        logger.warning(
            f"Failed to record blocked goal state after start follow-up failure goal_id={snapshot.goal.id}: {exc}",
            exc_info=True,
        )
        return None


def _error_payload_from_exception(exc: Exception) -> dict[str, str]:
    return {
        "error_type": redact_text(type(exc).__name__, max_chars=256),
        "error_message": redact_text(str(exc)),
    }


__all__ = [
    "create_goal_start_follow_up_run",
    "goal_start_follow_up_call_id",
    "goal_start_follow_up_part_id",
    "goal_start_follow_up_prompt",
    "run_goal_start_follow_up",
]
