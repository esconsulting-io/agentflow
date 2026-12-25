"""Run agent and goal follow-ups from a queued artifact action."""

from __future__ import annotations

from typing import Any

from agentflow_core.agents.goal_background_run_guard import GoalBackgroundRunInFlightError
from agentflow_core.agents.goal_follow_up_context import load_goal_follow_up_context
from agentflow_core.agents.goal_progress_follow_up import record_goal_progress_busy_failure, run_goal_progress_follow_up
from agentflow_core.agents.goal_turn_contract import enforce_goal_turn_contract
from agentflow_core.agents.root_agent_follow_up_service import trigger_agent_follow_up
from agentflow_core.artifacts.context_writer import ARTIFACT_ACTION_PART_ID_PREFIX
from agentflow_core.artifacts.follow_up import (
    ARTIFACT_ACTION_PART_ID_PAYLOAD_KEY,
    ArtifactActionFollowUp,
    artifact_action_follow_up_call_id,
    artifact_action_follow_up_display,
    build_artifact_action_follow_up_prompt,
)
from agentflow_core.context.tool_context import get_user_id
from agentflow_core.execution.background_errors import BackgroundTurnDeferred
from agentflow_core.execution.runtime_context import AgentInvocationMode, RuntimeContext
from agentflow_core.goal_runs.goal_service import GoalService
from agentflow_core.goals.models import GoalCheckpoint, GoalSnapshot
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins.knowledge_scope import KnowledgeBaseScopeProjection
from agentflow_core.security.redaction import error_payload_from_exception, redact_text, redact_value
from agentflow_core.settings.run_preferences import load_follow_up_memory_capabilities

logger = get_logger()
_FAILURE_ACTOR_ID = "artifact_action_follow_up"
_FAILURE_STATUS_MESSAGE = (
    "I saw the artifact action but couldn't continue the active goal automatically. "
    "Review the conversation and send a message to continue."
)


async def trigger_artifact_action_follow_up(
    *,
    conversation_id: str,
    artifact_id: str,
    artifact_type: str,
    label: str,
    action_name: str,
    event_id: str,
    artifact_action_part_id: str,
    summary: dict[str, Any],
    seed_part_id: str,
    knowledge_base_scope: KnowledgeBaseScopeProjection | None = None,
) -> ArtifactActionFollowUp:
    """Queue a hidden root-agent follow-up for an artifact action.

    The action context is already persisted before this function is queued. The
    prompt is still self-contained because Responses API chaining may send only
    the latest user message rather than replaying every system-event part.
    """
    prompt = build_artifact_action_follow_up_prompt(
        artifact_id=artifact_id,
        artifact_type=artifact_type,
        label=label,
        action_name=action_name,
        event_id=event_id,
        artifact_action_part_id=artifact_action_part_id,
        summary=summary,
    )
    run_user_id = get_user_id()
    goal_context = await load_goal_follow_up_context(conversation_id=conversation_id, run_user_id=run_user_id)
    if goal_context is not None:
        request_context = goal_context.request_context
        if request_context.knowledge_base_scope is None:
            request_context.knowledge_base_scope = knowledge_base_scope
    else:
        request_context = RuntimeContext(
            agent_invocation_mode=AgentInvocationMode.DIRECT,
            knowledge_base_scope=knowledge_base_scope,
            **await load_follow_up_memory_capabilities(conversation_id, run_user_id),
        )
    try:
        result = await trigger_agent_follow_up(
            conversation_id=conversation_id,
            prompt=prompt,
            seed_part_id=seed_part_id,
            trigger_type="artifact_action_follow_up",
            trigger_display=artifact_action_follow_up_display(label=label, action_name=action_name),
            call_id_prefix="artifact_follow_up",
            root_call_id=artifact_action_follow_up_call_id(
                artifact_id=artifact_id,
                action_name=action_name,
                event_id=event_id,
            ),
            extra_metadata={
                "fully_hidden": True,
                "artifact_id": artifact_id,
                "artifact_type": artifact_type,
                "action_name": action_name,
                "event_id": event_id,
                ARTIFACT_ACTION_PART_ID_PAYLOAD_KEY: artifact_action_part_id,
            },
            run_on_incomplete_duplicate_seed=True,
            background=True,
            run_kwargs={"request_context": request_context},
        )
    except BackgroundTurnDeferred:
        raise
    except Exception as exc:  # noqa: BLE001 - artifact follow-up failures should be visible on active goals
        if goal_context is not None:
            await _record_goal_follow_up_failure(
                goal_context.snapshot,
                artifact_action_part_id=artifact_action_part_id,
                error=error_payload_from_exception(exc),
            )
        raise
    if result.failed:
        if goal_context is not None:
            await _record_goal_follow_up_failure_or_raise(
                goal_context.snapshot,
                artifact_action_part_id=artifact_action_part_id,
                error=result.error,
                failure_context="artifact action follow-up run failure",
            )
        logger.error(
            "Artifact action follow-up run failed",
            event="artifact.follow_up.run_failed",
            data={
                "conversation_id": conversation_id,
                "artifact_id": artifact_id,
                "artifact_type": artifact_type,
                "action_name": action_name,
                "event_id": event_id,
                "error": result.error,
            },
        )
    elif goal_context is not None and result.root_call_id is not None:
        await enforce_goal_turn_contract(goal_context.snapshot.goal.id, result.root_call_id)
    elif goal_context is not None and not result.skipped:
        await _record_goal_follow_up_failure_or_raise(
            goal_context.snapshot,
            artifact_action_part_id=artifact_action_part_id,
            error={
                "error_type": "MissingRootCallId",
                "error_message": "Artifact action follow-up did not produce a root call id.",
            },
            failure_context="missing artifact action follow-up root call id",
        )
    return ArtifactActionFollowUp(
        seed_part_id=result.seed_part_id,
        skipped=result.skipped,
        error=result.error,
    )


async def trigger_goal_progress_after_artifact_action(
    *,
    conversation_id: str,
    artifact_action_part_id: str,
    knowledge_base_scope: KnowledgeBaseScopeProjection | None = None,
) -> None:
    """Resume active goal progress after a durable artifact action context row exists."""
    snapshot = await GoalService.get_active_goal(conversation_id)
    if snapshot is None or snapshot.goal.status not in {"in_progress", "waiting"}:
        return
    if not _artifact_action_matches_waiting_goal(snapshot, artifact_action_part_id):
        return
    try:
        updated_snapshot = await run_goal_progress_follow_up(
            snapshot,
            reason_key=f"artifact_action:{artifact_action_part_id}",
            allow_waiting_start=True,
            fallback_knowledge_base_scope=knowledge_base_scope,
        )
    except (GoalBackgroundRunInFlightError, BackgroundTurnDeferred):
        raise
    except Exception as exc:  # noqa: BLE001 - keep goal state observable, then let the batch job fail.
        await _record_goal_follow_up_failure(
            snapshot,
            artifact_action_part_id=artifact_action_part_id,
            error=error_payload_from_exception(exc),
        )
        raise
    if updated_snapshot is None:
        await _record_goal_follow_up_failure_or_raise(
            snapshot,
            artifact_action_part_id=artifact_action_part_id,
            error={
                "error_type": "MissingGoalProgressSnapshot",
                "error_message": "Artifact action goal progress follow-up did not update the goal.",
            },
            failure_context="missing artifact action goal progress snapshot",
        )


async def record_artifact_goal_progress_busy_failure(
    *,
    conversation_id: str,
    artifact_action_part_id: str,
) -> GoalSnapshot | None:
    snapshot = await GoalService.get_active_goal(conversation_id)
    if snapshot is None:
        return None
    return await record_goal_progress_busy_failure(
        snapshot,
        idempotency_key=f"artifact_action_busy:{snapshot.goal.id}:{artifact_action_part_id}",
    )


def _artifact_action_matches_waiting_goal(snapshot: GoalSnapshot, artifact_action_part_id: str) -> bool:
    waiting_on_artifact = snapshot.goal.extra_metadata.get("waiting_on_artifact")
    if not isinstance(waiting_on_artifact, dict):
        return False
    artifact_id = waiting_on_artifact.get("artifact_id")
    if not isinstance(artifact_id, str) or not artifact_id:
        return False
    return artifact_action_part_id.startswith(f"{ARTIFACT_ACTION_PART_ID_PREFIX}{artifact_id}_")


async def _record_goal_follow_up_failure(
    snapshot: GoalSnapshot,
    *,
    artifact_action_part_id: str,
    error: dict[str, Any] | None,
) -> GoalSnapshot | None:
    try:
        return await GoalService.record_checkpoint(
            snapshot.goal.id,
            GoalCheckpoint(
                expected_version=snapshot.goal.version,
                outcome="block",
                actor_type="system",
                actor_id=_FAILURE_ACTOR_ID,
                summary="Artifact action follow-up failed.",
                status_message=_FAILURE_STATUS_MESSAGE,
                idempotency_key=f"artifact_action_follow_up_failure:{snapshot.goal.id}:{artifact_action_part_id}",
                metadata={
                    ARTIFACT_ACTION_PART_ID_PAYLOAD_KEY: artifact_action_part_id,
                    "error": redact_value(error or {}),
                },
            ),
        )
    except Exception as exc:  # noqa: BLE001 - preserve original follow-up issue as primary signal
        logger.warning(
            f"Failed to record blocked goal state after artifact action follow-up failure "
            f"goal_id={snapshot.goal.id}: {redact_text(str(exc))}",
            event="artifact.follow_up.blocked_goal_record_failed",
            exc_info=True,
        )
        return None


async def _record_goal_follow_up_failure_or_raise(
    snapshot: GoalSnapshot,
    *,
    artifact_action_part_id: str,
    error: dict[str, Any] | None,
    failure_context: str,
) -> GoalSnapshot:
    recorded = await _record_goal_follow_up_failure(
        snapshot,
        artifact_action_part_id=artifact_action_part_id,
        error=error,
    )
    if recorded is None:
        raise RuntimeError(f"Failed to record blocked goal state after {failure_context}.")
    return recorded


__all__ = [
    "record_artifact_goal_progress_busy_failure",
    "trigger_artifact_action_follow_up",
    "trigger_goal_progress_after_artifact_action",
]
