"""Continue active goals after a checkpoint says more agent work remains."""

from __future__ import annotations

import hashlib
from typing import Any

from framework.execution.runtime_context import RuntimeContext
from framework.goals.models import GoalCheckpoint, GoalSnapshot
from framework.goals.turn_context import add_goal_prompt_blocks, goal_action_instruction_lines
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text, redact_value
from framework.services.agent_chat_runtime import finish_conversation_run_best_effort, start_conversation_run
from framework.services.agent_follow_up_service import trigger_agent_follow_up
from framework.services.conversation_service import ConversationService
from framework.services.goal_checkpoint_controller import checkpoint_active_goal_after_completed_run
from framework.services.goal_service import GoalService

logger = get_logger()

_TRIGGER_TYPE = "goal_progress"
_TRIGGER_DISPLAY = "Continuing goal"
_CALL_ID_PREFIX = "goal_progress"
_FAILURE_ACTOR_ID = "goal_progress_follow_up"
_MISSING_CHECKPOINT_STATUS_MESSAGE = (
    "I made progress but couldn't update the goal state automatically. Send a message to continue."
)
_STEP_LIMIT_STATUS_MESSAGE = (
    "I reached the automatic goal step limit. Review the progress so far and send a message to continue."
)
_NO_PROGRESS_STATUS_MESSAGE = (
    "I took an automatic goal step but couldn't detect progress. "
    "Review the conversation and send a message to continue."
)
_MAX_AUTOMATIC_STEPS = 5


async def run_goal_progress_follow_up(
    snapshot: GoalSnapshot,
    *,
    max_steps: int = _MAX_AUTOMATIC_STEPS,
    reason_key: str | None = None,
    allow_waiting_start: bool = False,
) -> GoalSnapshot | None:
    """Run bounded hidden follow-up turns while a goal still needs agent work."""
    current = snapshot
    for step in range(max_steps):
        if current.goal.status != "in_progress" and not (
            allow_waiting_start and step == 0 and current.goal.status == "waiting"
        ):
            return current

        conversation_run_id: str | None = None

        try:
            root_call_id = goal_progress_follow_up_call_id(
                current.goal.id,
                current.goal.version,
                reason_key=reason_key,
            )
            seed_part_id = goal_progress_follow_up_part_id(
                current.goal.id,
                current.goal.version,
                reason_key=reason_key,
            )
            conversation_run_id = await _create_progress_run(
                current,
                root_call_id=root_call_id,
                seed_part_id=seed_part_id,
            )
            request_context = RuntimeContext()
            add_goal_prompt_blocks(request_context, snapshot=current)
            follow_up = await trigger_agent_follow_up(
                conversation_id=current.goal.conversation_id,
                prompt=goal_progress_follow_up_prompt(current),
                seed_part_id=seed_part_id,
                trigger_type=_TRIGGER_TYPE,
                trigger_display=_TRIGGER_DISPLAY,
                call_id_prefix=_CALL_ID_PREFIX,
                root_call_id=root_call_id,
                extra_metadata={
                    "goal_id": current.goal.id,
                    "goal_version": current.goal.version,
                    **({"reason_key": reason_key} if reason_key else {}),
                },
                run_on_duplicate_seed=True,
                run_kwargs={"request_context": request_context},
                conversation_run_id=conversation_run_id,
            )
        except Exception as exc:  # noqa: BLE001 - goal progress failures should become visible goal state
            error = _error_payload_from_exception(exc)
            logger.warning(
                f"Goal progress follow-up failed for goal_id={current.goal.id}: {redact_text(str(exc))}",
                exc_info=True,
            )
            if conversation_run_id is not None:
                await finish_conversation_run_best_effort(
                    run_id=conversation_run_id,
                    status="failed",
                    error_info=error,
                )
            return await _record_progress_failure(current, error)

        if follow_up.failed:
            await finish_conversation_run_best_effort(
                run_id=conversation_run_id,
                status="failed",
                error_info=follow_up.error,
            )
            return await _record_progress_failure(current, follow_up.error)

        await finish_conversation_run_best_effort(run_id=conversation_run_id, status="completed")
        if follow_up.skipped or follow_up.root_call_id is None:
            return await _record_missing_checkpoint(current)

        checkpoint = await checkpoint_active_goal_after_completed_run(
            conversation_id=current.goal.conversation_id,
            root_call_id=follow_up.root_call_id,
            goal_id=current.goal.id,
            expected_goal_version=current.goal.version,
        )
        if checkpoint is None:
            return await _record_missing_checkpoint(current)
        if not _made_meaningful_progress(current, checkpoint):
            return await _record_no_progress(checkpoint)
        current = checkpoint

    if current.goal.status == "in_progress":
        logger.warning(
            "Goal reached max automatic progress steps without completion",
            data={"goal_id": current.goal.id, "conversation_id": current.goal.conversation_id, "max_steps": max_steps},
        )
        return await _record_step_limit(current)
    return current


async def _create_progress_run(
    snapshot: GoalSnapshot,
    *,
    root_call_id: str,
    seed_part_id: str,
) -> str:
    existing = await ConversationService.get_run_by_root_call_id(root_call_id)
    if existing is not None:
        return existing.id

    conversation = await ConversationService.get_conversation(snapshot.goal.conversation_id)
    if conversation is None or not conversation.agent_id:
        raise ValueError(
            f"Conversation '{snapshot.goal.conversation_id}' is missing an agent_id required for progress."
        )

    return await start_conversation_run(
        conversation_id=snapshot.goal.conversation_id,
        message_id=seed_part_id,
        root_call_id=root_call_id,
        user_id=snapshot.goal.created_by_user_id,
        agent_id=conversation.agent_id,
        stream=False,
        origin_type=_TRIGGER_TYPE,
    )


def goal_progress_follow_up_call_id(goal_id: str, version: int, *, reason_key: str | None = None) -> str:
    digest = hashlib.sha256(_goal_progress_follow_up_id_source(goal_id, version, reason_key).encode()).hexdigest()
    return f"goal_progress_{digest[:32]}"


def goal_progress_follow_up_part_id(goal_id: str, version: int, *, reason_key: str | None = None) -> str:
    digest = hashlib.sha256(_goal_progress_follow_up_id_source(goal_id, version, reason_key).encode()).hexdigest()
    return f"msg_goalprogress_{digest[:32]}"


def _goal_progress_follow_up_id_source(goal_id: str, version: int, reason_key: str | None) -> str:
    if reason_key is None:
        return f"{goal_id}:{version}"
    return f"{goal_id}:{version}:{reason_key}"


def goal_progress_follow_up_prompt(snapshot: GoalSnapshot) -> str:
    open_criteria = [
        criterion.title
        for criterion in sorted(snapshot.criteria, key=lambda item: (item.ordinal, item.id))
        if criterion.status in {"pending", "in_progress"}
    ]
    open_lines = [f"- {title}" for title in open_criteria] or ["- No explicit open criteria remain."]
    return "\n".join(
        [
            "Continue working on the active goal.",
            "",
            "Use the current durable goal state and conversation history to take the next concrete step, including a "
            "durable workflow-backed wait or delay when tactful timing, another person's response, or an external "
            "system state is the real blocker. Do not wait for another user message unless you need information, "
            "approval, review, or an external event.",
            "",
            f"Objective: {snapshot.goal.objective}",
            "",
            "Open criteria:",
            *open_lines,
            "",
            "Goal-mode rules:",
            *[f"- {line}" for line in goal_action_instruction_lines()],
            "",
            "If the open criteria are now satisfied without violating the rules above, provide the final result or "
            "summary in this response.",
        ]
    )


async def _record_progress_failure(snapshot: GoalSnapshot, error: dict[str, Any] | None) -> GoalSnapshot | None:
    return await _record_blocked_checkpoint(
        snapshot,
        summary="Automatic goal progress failed.",
        status_message=_MISSING_CHECKPOINT_STATUS_MESSAGE,
        idempotency_key=f"goal_progress_failure:{snapshot.goal.id}:{snapshot.goal.version}",
        metadata={"error": redact_value(error or {})},
    )


async def _record_missing_checkpoint(snapshot: GoalSnapshot) -> GoalSnapshot | None:
    return await _record_blocked_checkpoint(
        snapshot,
        summary="Automatic goal progress did not update the goal state.",
        status_message=_MISSING_CHECKPOINT_STATUS_MESSAGE,
        idempotency_key=f"goal_progress_missing_checkpoint:{snapshot.goal.id}:{snapshot.goal.version}",
    )


async def _record_step_limit(snapshot: GoalSnapshot) -> GoalSnapshot | None:
    return await _record_blocked_checkpoint(
        snapshot,
        summary="Automatic goal progress reached the step limit.",
        status_message=_STEP_LIMIT_STATUS_MESSAGE,
        idempotency_key=f"goal_progress_step_limit:{snapshot.goal.id}:{snapshot.goal.version}",
    )


async def _record_no_progress(snapshot: GoalSnapshot) -> GoalSnapshot | None:
    return await _record_blocked_checkpoint(
        snapshot,
        summary="Automatic goal progress did not make a detectable goal-state update.",
        status_message=_NO_PROGRESS_STATUS_MESSAGE,
        idempotency_key=f"goal_progress_no_progress:{snapshot.goal.id}:{snapshot.goal.version}",
    )


async def _record_blocked_checkpoint(
    snapshot: GoalSnapshot,
    *,
    summary: str,
    status_message: str,
    idempotency_key: str,
    metadata: dict[str, Any] | None = None,
) -> GoalSnapshot | None:
    try:
        return await GoalService.record_checkpoint(
            snapshot.goal.id,
            GoalCheckpoint(
                expected_version=snapshot.goal.version,
                outcome="block",
                actor_type="system",
                actor_id=_FAILURE_ACTOR_ID,
                summary=summary,
                status_message=status_message,
                idempotency_key=idempotency_key,
                metadata=metadata or {},
            ),
        )
    except Exception as exc:  # noqa: BLE001 - preserve original progress issue as primary signal
        logger.warning(
            f"Failed to record blocked goal state after progress follow-up issue goal_id={snapshot.goal.id}: "
            f"{redact_text(str(exc))}",
            exc_info=True,
        )
        return None


def _made_meaningful_progress(previous: GoalSnapshot, current: GoalSnapshot) -> bool:
    return _progress_signature(previous) != _progress_signature(current)


def _progress_signature(snapshot: GoalSnapshot) -> tuple[Any, ...]:
    return (
        snapshot.goal.status,
        snapshot.goal.current_summary or "",
        snapshot.goal.current_status_message or "",
        tuple(
            (
                criterion.id,
                criterion.status,
                criterion.note or "",
                tuple(
                    (evidence.source_type, evidence.source_id, evidence.summary)
                    for evidence in sorted(
                        criterion.evidence,
                        key=lambda item: (item.source_type, item.source_id, item.summary),
                    )
                ),
            )
            for criterion in sorted(snapshot.criteria, key=lambda item: (item.ordinal, item.id))
        ),
    )


def _error_payload_from_exception(exc: Exception) -> dict[str, str]:
    return {
        "error_type": redact_text(type(exc).__name__, max_chars=256),
        "error_message": redact_text(str(exc)),
    }


__all__ = [
    "goal_progress_follow_up_call_id",
    "goal_progress_follow_up_part_id",
    "goal_progress_follow_up_prompt",
    "run_goal_progress_follow_up",
]
