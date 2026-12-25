"""Start root-agent work after a user creates a conversation goal."""

from __future__ import annotations

import hashlib
from typing import Any

from agentflow_core.agents.goal_background_run_guard import (
    enforce_goal_background_turn_budget,
    ensure_goal_background_run_slot,
)
from agentflow_core.agents.goal_follow_up_context import load_goal_follow_up_context
from agentflow_core.agents.goal_turn_contract import enforce_goal_turn_contract
from agentflow_core.agents.root_agent_follow_up_service import trigger_agent_follow_up
from agentflow_core.batch.goal_start_jobs import enqueue_goal_start_follow_up
from agentflow_core.chat_runs.agent_chat_runtime import settle_conversation_run, start_conversation_run
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.base import ConversationRunData
from agentflow_core.execution.background_errors import BackgroundTurnDeferred
from agentflow_core.execution.model_policy_snapshot import RuntimeModelPolicyOverlay
from agentflow_core.goal_runs.goal_service import GoalService
from agentflow_core.goals.models import GoalCheckpoint, GoalSnapshot
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins.budget_context import BudgetContext
from agentflow_core.security.redaction import error_payload_from_exception, redact_value
from agentflow_core.utils.json_types import JsonObject

logger = get_logger()

_TRIGGER_TYPE = "goal_started"
_TRIGGER_DISPLAY = "Goal started"
_CALL_ID_PREFIX = "goal_start"
_FAILURE_TRIGGER_ID = "goal_start_follow_up"
_FAILURE_STATUS_MESSAGE = (
    "I couldn't start working on this goal automatically. Send a message in the conversation to continue."
)
_BUSY_STATUS_MESSAGE = "I couldn't start work because the conversation stayed busy; send a message to continue."


async def create_goal_start_follow_up_run(
    *,
    snapshot: GoalSnapshot,
    user_id: str,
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
        execution_kind="background",
    )
    run = await ConversationService.get_run(run_id)
    if run is None:
        raise RuntimeError(f"Goal start conversation run disappeared after creation: {run_id}")
    return run


async def create_and_enqueue_goal_start_follow_up(
    *,
    snapshot: GoalSnapshot,
    user_id: str,
    agent_id: str,
    model_policy_overlay: RuntimeModelPolicyOverlay | None,
    budget_context: BudgetContext,
) -> ConversationRunData:
    """Create the hidden start run and enqueue the worker job that consumes it."""
    run = await create_goal_start_follow_up_run(
        snapshot=snapshot,
        user_id=user_id,
        agent_id=agent_id,
    )
    if run.root_call_id is None:
        raise RuntimeError("Goal start run has no root call id")  # created and looked up by its root call id
    await enqueue_goal_start_follow_up(
        goal_id=snapshot.goal.id,
        conversation_id=snapshot.goal.conversation_id,
        conversation_run_id=run.id,
        root_call_id=run.root_call_id,
        user_id=user_id,
        model_policy_overlay=model_policy_overlay,
        budget_context=budget_context,
    )
    return run


async def run_goal_start_follow_up(
    snapshot: GoalSnapshot,
    *,
    conversation_run_id: str | None = None,
    root_call_id: str | None = None,
) -> GoalSnapshot | None:
    """Run the root agent from a hidden seed after a goal is created."""
    root_call_id = root_call_id or goal_start_follow_up_call_id(snapshot.goal.id)
    context = await load_goal_follow_up_context(
        conversation_id=snapshot.goal.conversation_id,
        goal_id=snapshot.goal.id,
    )
    if context is None:
        await settle_conversation_run(run_id=conversation_run_id, status="completed")
        return None

    await ensure_goal_background_run_slot(
        conversation_id=context.snapshot.goal.conversation_id,
        root_call_id=root_call_id,
    )
    budget_checkpoint = await enforce_goal_background_turn_budget(
        context.snapshot, root_call_id=root_call_id, seed_part_id=goal_start_follow_up_part_id(snapshot.goal.id)
    )
    if budget_checkpoint is not None:
        await settle_conversation_run(run_id=conversation_run_id, status="cancelled")
        return budget_checkpoint
    try:
        follow_up = await trigger_agent_follow_up(
            conversation_id=context.snapshot.goal.conversation_id,
            prompt=goal_start_follow_up_prompt(context.snapshot),
            seed_part_id=goal_start_follow_up_part_id(snapshot.goal.id),
            trigger_type=_TRIGGER_TYPE,
            trigger_display=_TRIGGER_DISPLAY,
            call_id_prefix=_CALL_ID_PREFIX,
            root_call_id=root_call_id,
            extra_metadata={"goal_id": snapshot.goal.id},
            run_on_incomplete_duplicate_seed=True,
            background=True,
            run_kwargs={"request_context": context.request_context},
            conversation_run_id=conversation_run_id,
            run_user_id=context.snapshot.goal.created_by_user_id,
        )
    except BackgroundTurnDeferred:
        raise
    except Exception as exc:  # noqa: BLE001 - goal startup failures should become visible goal state
        logger.warning(
            "Goal start follow-up failed",
            event="goal_start_follow_up_failed",
            data={"goal_id": snapshot.goal.id, "error_type": type(exc).__name__},
            exc_info=True,
        )
        return await _record_follow_up_failure(snapshot, error_payload_from_exception(exc))
    # trigger_agent_follow_up settled the run under its root-turn lease.
    if follow_up.failed:
        return await _record_follow_up_failure(snapshot, follow_up.error)
    if follow_up.skipped and follow_up.root_call_id is None:
        return await _record_follow_up_failure(
            snapshot,
            {
                "error_type": "FollowUpSkipped",
                "error_message": "Goal start follow-up skipped before the agent produced a response.",
            },
        )
    if follow_up.root_call_id is None:
        return await _record_follow_up_failure(
            snapshot,
            {
                "error_type": "MissingRootCallId",
                "error_message": "Goal start follow-up did not produce a root call id.",
            },
        )
    try:
        return await enforce_goal_turn_contract(context.snapshot.goal.id, follow_up.root_call_id)
    except Exception as exc:  # noqa: BLE001 - failed finalization must leave visible goal state.
        logger.warning(
            "Goal start turn contract failed",
            event="goal_start_contract_failed",
            data={"goal_id": context.snapshot.goal.id, "error_type": type(exc).__name__},
            exc_info=True,
        )
        current = await GoalService.get_goal(context.snapshot.goal.id)
        if current is None:
            return None
        return await _record_follow_up_failure(
            current,
            error_payload_from_exception(exc),
        )


def goal_start_follow_up_call_id(goal_id: str) -> str:
    digest = hashlib.sha256(goal_id.encode()).hexdigest()
    return f"goal_start_{digest[:32]}"


def goal_start_follow_up_part_id(goal_id: str) -> str:
    digest = hashlib.sha256(goal_id.encode()).hexdigest()
    return f"msg_goalstart_{digest[:32]}"


def goal_start_follow_up_prompt(snapshot: GoalSnapshot) -> str:
    criteria = sorted(snapshot.criteria, key=lambda item: (item.ordinal, item.id))
    criteria_lines = [f"- {criterion.title}" for criterion in criteria] or ["- No success criteria yet."]
    intake_lines = (
        [
            "",
            "First order of business: run a compact intake. Draft 1-5 concrete success criteria with "
            "update_goal_criteria, and confirm with the user only if the objective is genuinely ambiguous. "
            "Then proceed.",
        ]
        if not criteria
        else []
    )
    return "\n".join(
        [
            "The user just started a new goal for this conversation.",
            "",
            "Take the next useful step if one is timely. A useful step can be a "
            "durable wait or delay when tactful timing, another person's response, or an external "
            "system state is the real blocker. If the goal requires information, approval, review, or an external "
            "wait before progress can continue, ask for or request that next step instead of simulating it. Then end "
            "this turn in a declared state: a durable wait, a user request, a block, completion with evidence, or "
            "cancellation. Waiting is a valid and often correct ending.",
            *intake_lines,
            "",
            f"Objective: {snapshot.goal.objective}",
            "",
            "Acceptance criteria:",
            *criteria_lines,
            "",
            "Reply with the first concrete progress update, result, question, or next action for this goal.",
        ]
    )


async def _record_follow_up_failure(snapshot: GoalSnapshot, error: dict[str, Any] | None) -> GoalSnapshot | None:
    return await _record_start_block(
        snapshot,
        summary="Goal start follow-up failed.",
        status_message=_FAILURE_STATUS_MESSAGE,
        idempotency_key=f"goal_start_failure:{snapshot.goal.id}",
        metadata={"error": redact_value(error or {})},
    )


async def _record_start_block(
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
    except Exception as exc:  # noqa: BLE001 - preserve the original follow-up failure as the primary signal
        logger.warning(
            "Failed to record blocked goal state after start follow-up failure",
            event="goal_start_follow_up_block_failed",
            data={"goal_id": snapshot.goal.id, "error_type": type(exc).__name__},
            exc_info=True,
        )
        return None


async def record_goal_start_follow_up_failure(
    snapshot: GoalSnapshot,
    error: JsonObject | None,
) -> GoalSnapshot | None:
    return await _record_follow_up_failure(snapshot, error)


async def record_goal_start_busy_failure(snapshot: GoalSnapshot) -> GoalSnapshot | None:
    return await _record_start_block(
        snapshot,
        summary="Goal start deferred too many times.",
        status_message=_BUSY_STATUS_MESSAGE,
        idempotency_key=f"goal_start_busy:{snapshot.goal.id}:{snapshot.goal.version}",
    )


__all__ = [
    "create_and_enqueue_goal_start_follow_up",
    "create_goal_start_follow_up_run",
    "goal_start_follow_up_call_id",
    "goal_start_follow_up_part_id",
    "goal_start_follow_up_prompt",
    "record_goal_start_busy_failure",
    "record_goal_start_follow_up_failure",
    "run_goal_start_follow_up",
]
