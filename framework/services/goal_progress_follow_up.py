"""Continue active goals after a checkpoint says more agent work remains."""

from __future__ import annotations

import hashlib
from typing import Any

from framework.goals.models import GoalCheckpoint, GoalSnapshot
from framework.goals.prompt_json import json_for_goal_prompt
from framework.knowledge.scope_policy import KnowledgeBaseScopeProjection
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import error_payload_from_exception, redact_text, redact_value
from framework.services.agent_chat_runtime import finish_conversation_run_best_effort, start_conversation_run
from framework.services.conversation_service import ConversationService
from framework.services.goal_background_run_guard import (
    enforce_goal_background_turn_budget,
    ensure_goal_background_run_slot,
)
from framework.services.goal_follow_up_context import load_goal_follow_up_context
from framework.services.goal_service import GoalService
from framework.services.goal_turn_contract import enforce_goal_turn_contract
from framework.services.goal_turn_review import review_goal_turn_best_effort
from framework.services.root_agent_follow_up_service import trigger_agent_follow_up

logger = get_logger()

_TRIGGER_TYPE = "goal_progress"
_TRIGGER_DISPLAY = "Continuing goal"
_CALL_ID_PREFIX = "goal_progress"
_FAILURE_TRIGGER_ID = "goal_progress_follow_up"
_MISSING_CHECKPOINT_STATUS_MESSAGE = (
    "I made progress but couldn't update the goal state automatically. Send a message to continue."
)
_BUSY_STATUS_MESSAGE = "I couldn't continue work because the conversation stayed busy; send a message to continue."


async def run_goal_progress_follow_up(
    snapshot: GoalSnapshot,
    *,
    reason_key: str | None = None,
    seed_note: str | None = None,
    allow_waiting_start: bool = False,
    run_user_id: str | None = None,
    expected_start_version: int | None = None,
    wake_reason: str | None = None,
    wake_payload: dict[str, Any] | None = None,
    fallback_knowledge_base_scope: KnowledgeBaseScopeProjection | None = None,
) -> GoalSnapshot | None:
    """Run one hidden follow-up turn for an active goal."""
    if (wake_reason is None) != (wake_payload is None):
        raise ValueError("wake_reason and wake_payload must be provided together")
    current = snapshot
    if current.goal.status != "in_progress" and not (allow_waiting_start and current.goal.status == "waiting"):
        return current

    context_kwargs: dict[str, Any] = {}
    if fallback_knowledge_base_scope is not None:
        context_kwargs["fallback_knowledge_base_scope"] = fallback_knowledge_base_scope
    context = await load_goal_follow_up_context(
        conversation_id=current.goal.conversation_id,
        goal_id=current.goal.id,
        **context_kwargs,
    )
    if context is None:
        return current
    current = context.snapshot
    if expected_start_version is not None and current.goal.version != expected_start_version:
        return current
    if current.goal.status != "in_progress" and not (allow_waiting_start and current.goal.status == "waiting"):
        return current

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
    await ensure_goal_background_run_slot(
        conversation_id=current.goal.conversation_id,
        root_call_id=root_call_id,
    )
    budget_checkpoint = await enforce_goal_background_turn_budget(current, root_call_id=root_call_id)
    if budget_checkpoint is not None:
        return budget_checkpoint
    conversation_run_id: str | None = None
    try:
        effective_run_user_id = current.goal.created_by_user_id if run_user_id is None else run_user_id
        if effective_run_user_id is None:
            raise ValueError("Goal progress follow-up requires a run user.")
        conversation_run_id = await _create_progress_run(
            current,
            root_call_id=root_call_id,
            seed_part_id=seed_part_id,
            run_user_id=effective_run_user_id,
        )
        follow_up = await trigger_agent_follow_up(
            conversation_id=current.goal.conversation_id,
            prompt=goal_progress_follow_up_prompt(
                current,
                seed_note=seed_note,
                wake_reason=wake_reason,
                wake_payload=wake_payload,
            ),
            seed_part_id=seed_part_id,
            trigger_type=_TRIGGER_TYPE,
            trigger_display=_TRIGGER_DISPLAY,
            call_id_prefix=_CALL_ID_PREFIX,
            root_call_id=root_call_id,
            extra_metadata={
                "goal_id": current.goal.id,
                "goal_version": current.goal.version,
                **({"reason_key": reason_key} if reason_key else {}),
                **({"wake_reason": wake_reason, "wake_payload": wake_payload} if wake_reason is not None else {}),
            },
            run_on_duplicate_seed=True,
            run_kwargs={"request_context": context.request_context},
            conversation_run_id=conversation_run_id,
            run_user_id=effective_run_user_id,
        )
    except Exception as exc:  # noqa: BLE001 - goal progress failures should become visible goal state
        error = error_payload_from_exception(exc)
        logger.warning(
            "Goal progress follow-up failed",
            event="goal_progress_follow_up_failed",
            data={"goal_id": current.goal.id, "error_type": type(exc).__name__},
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
    if follow_up.skipped:
        contract_root_call_id = root_call_id
    elif follow_up.root_call_id is None:
        return await _record_progress_failure(
            current,
            {
                "error_type": "MissingRootCallId",
                "error_message": "Goal progress follow-up did not produce a root call id.",
            },
        )
    else:
        contract_root_call_id = follow_up.root_call_id
        await review_goal_turn_best_effort(
            conversation_id=current.goal.conversation_id,
            root_call_id=contract_root_call_id,
            goal_id=current.goal.id,
            expected_goal_version=current.goal.version,
        )

    try:
        return await enforce_goal_turn_contract(current.goal.id, contract_root_call_id)
    except Exception as exc:  # noqa: BLE001 - failed finalization must leave visible goal state.
        latest = await GoalService.get_goal(current.goal.id)
        if latest is None:
            return None
        return await _record_progress_failure(latest, error_payload_from_exception(exc))


async def _create_progress_run(
    snapshot: GoalSnapshot,
    *,
    root_call_id: str,
    seed_part_id: str,
    run_user_id: str,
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
        user_id=run_user_id,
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


def goal_progress_follow_up_prompt(
    snapshot: GoalSnapshot,
    *,
    seed_note: str | None = None,
    wake_reason: str | None = None,
    wake_payload: dict[str, Any] | None = None,
) -> str:
    if (wake_reason is None) != (wake_payload is None):
        raise ValueError("wake_reason and wake_payload must be provided together")
    open_criteria = [
        criterion.title
        for criterion in sorted(snapshot.criteria, key=lambda item: (item.ordinal, item.id))
        if criterion.status in {"pending", "in_progress"}
    ]
    open_lines = [f"- {title}" for title in open_criteria] or ["- No explicit open criteria remain."]
    lines = [
        *([seed_note, ""] if seed_note is not None else []),
        "Continue working on the active goal.",
        "",
        "Use the current durable goal state and conversation history to take the next useful step if one is "
        "timely, including a "
        "durable wait or delay when tactful timing, another person's response, or an external "
        "system state is the real blocker.",
        "End this turn in a declared state: a durable wait, a user request, a block, completion with evidence, "
        "or cancellation. Waiting is a valid and often correct ending.",
        "If this run started from a check-in, timeout, or stale external wait and waiting is still the right "
        "professional move, re-arm the durable wait with delay, wait_until, or wait_for_any. If waiting is no "
        "longer right, checkpoint the user-owned, blocked, complete, cancelled, or immediately actionable state "
        "before ending.",
        "",
        f"Objective: {snapshot.goal.objective}",
        "",
        "Open criteria:",
        *open_lines,
        "",
        "If the open criteria are now satisfied without violating the rules above, provide the final result or "
        "summary in this response.",
    ]
    if wake_reason is not None:
        lines.extend(
            [
                "",
                "<goal_wake>",
                json_for_goal_prompt({"reason": wake_reason, "payload": wake_payload}),
                "</goal_wake>",
            ]
        )
    return "\n".join(lines)


async def _record_progress_failure(snapshot: GoalSnapshot, error: dict[str, Any] | None) -> GoalSnapshot | None:
    return await _record_blocked_checkpoint(
        snapshot,
        summary="Automatic goal progress failed.",
        status_message=_MISSING_CHECKPOINT_STATUS_MESSAGE,
        idempotency_key=f"goal_progress_failure:{snapshot.goal.id}:{snapshot.goal.version}",
        metadata={"error": redact_value(error or {})},
    )


async def record_goal_progress_busy_failure(snapshot: GoalSnapshot, *, idempotency_key: str) -> GoalSnapshot | None:
    return await _record_blocked_checkpoint(
        snapshot,
        summary="Goal progress deferred too many times.",
        status_message=_BUSY_STATUS_MESSAGE,
        idempotency_key=idempotency_key,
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
                actor_id=_FAILURE_TRIGGER_ID,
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


__all__ = [
    "goal_progress_follow_up_call_id",
    "goal_progress_follow_up_part_id",
    "goal_progress_follow_up_prompt",
    "record_goal_progress_busy_failure",
    "run_goal_progress_follow_up",
]
