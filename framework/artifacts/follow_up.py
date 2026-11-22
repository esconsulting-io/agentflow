"""Artifact action follow-up execution.

An artifact action always records durable context first. Some actions also ask
the agent to respond immediately; this module owns that wake-up path so the
HTTP endpoint can stay focused on validation and persistence.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from typing import Any

from framework.artifacts.context_writer import ARTIFACT_ACTION_PART_ID_PREFIX
from framework.batch.job_store import JobMetadata, create_job
from framework.budget.context import BudgetContext
from framework.context.tool_context import get_user_id
from framework.database.connection import get_current_tenant
from framework.execution.model_policy_snapshot import RuntimeModelPolicyOverlay
from framework.execution.request_preparation import load_follow_up_memory_enabled
from framework.execution.runtime_context import AgentInvocationMode, RuntimeContext
from framework.execution.runtime_scope_snapshot import RuntimeScopeSnapshot
from framework.goals.models import GoalCheckpoint, GoalSnapshot
from framework.knowledge.scope_policy import KNOWLEDGE_BASE_SCOPE_PAYLOAD_KEY, KnowledgeBaseScopeProjection
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import error_payload_from_exception, redact_text, redact_value
from framework.services.goal_background_run_guard import GoalBackgroundRunInFlightError
from framework.services.goal_follow_up_context import load_goal_follow_up_context
from framework.services.goal_progress_follow_up import record_goal_progress_busy_failure, run_goal_progress_follow_up
from framework.services.goal_service import GoalService
from framework.services.goal_turn_contract import enforce_goal_turn_contract
from framework.services.goal_turn_review import review_goal_turn_best_effort
from framework.services.root_agent_follow_up_service import trigger_agent_follow_up

logger = get_logger()
_FAILURE_ACTOR_ID = "artifact_action_follow_up"
_FAILURE_STATUS_MESSAGE = (
    "I saw the artifact action but couldn't continue the active goal automatically. "
    "Review the conversation and send a message to continue."
)
ARTIFACT_ACTION_FOLLOW_UP_OPERATION = "artifact_action_follow_up"
GOAL_PROGRESS_AFTER_ARTIFACT_ACTION_OPERATION = "goal_progress_after_artifact_action"
ARTIFACT_ACTION_PART_ID_PAYLOAD_KEY = "artifact_action_part_id"


@dataclass(frozen=True)
class ArtifactActionFollowUp:
    """Result of an artifact action follow-up attempt.

    ``error`` mirrors the follow-up run's terminal failure info (``None`` for a
    clean completion or skip) so a discarded fire-and-forget result still leaves
    an observable failure trail in logs rather than reporting silent success.
    """

    seed_part_id: str
    skipped: bool
    error: dict[str, Any] | None = None


def artifact_action_follow_up_part_id(*, artifact_id: str, action_name: str, event_id: str) -> str:
    """Deterministic hidden user-part id for one artifact action event."""
    return f"msg_art_{artifact_id}_{action_name}_{event_id}"


def _artifact_action_event_digest(*, artifact_id: str, action_name: str, event_id: str) -> str:
    return hashlib.sha256(f"{artifact_id}|{action_name}|{event_id}".encode()).hexdigest()[:32]


def artifact_action_follow_up_call_id(*, artifact_id: str, action_name: str, event_id: str) -> str:
    """Deterministic root call id for one artifact action follow-up run."""
    digest = _artifact_action_event_digest(artifact_id=artifact_id, action_name=action_name, event_id=event_id)
    return f"artifact_follow_up_{digest}"


def artifact_action_follow_up_job_id(*, artifact_id: str, action_name: str, event_id: str) -> str:
    """Deterministic batch job id for one artifact action follow-up."""
    digest = _artifact_action_event_digest(artifact_id=artifact_id, action_name=action_name, event_id=event_id)
    return f"artifact_goal_follow_up_{digest}"


def goal_progress_after_artifact_action_job_id(*, conversation_id: str, artifact_action_part_id: str) -> str:
    """Deterministic batch job id for resuming goal progress after an artifact action."""
    digest = hashlib.sha256(f"{conversation_id}|{artifact_action_part_id}".encode()).hexdigest()
    return f"artifact_goal_progress_{digest[:32]}"


def artifact_action_follow_up_display(*, label: str, action_name: str) -> str:
    """User-facing timeline label for the hidden follow-up seed event."""
    action_label = action_name.replace("_", " ")
    return f"{label}: {action_label}"


async def _enqueue_artifact_goal_job(
    *,
    operation: str,
    job_id: str,
    user_id: str,
    config: dict[str, Any],
    knowledge_base_scope: KnowledgeBaseScopeProjection | None,
    model_policy_overlay: RuntimeModelPolicyOverlay | None,
    runtime_scope_snapshot: RuntimeScopeSnapshot | None,
    budget_context: BudgetContext,
) -> str:
    tenant_id = get_current_tenant()
    if not tenant_id:
        raise ValueError(f"{operation} job requires tenant context")
    if knowledge_base_scope is not None:
        config = {**config, KNOWLEDGE_BASE_SCOPE_PAYLOAD_KEY: knowledge_base_scope.to_payload()}
    metadata = JobMetadata(
        operation=operation,
        tenant_id=tenant_id,
        config=config,
        budget_context=budget_context.model_dump(mode="json", by_alias=True),
        model_policy_overlay=model_policy_overlay,
        runtime_scope_snapshot=runtime_scope_snapshot,
    )
    try:
        await create_job(job_id, user_id, [], metadata)
    except Exception as exc:
        logger.error(
            f"Failed to enqueue artifact goal batch job {job_id}: {redact_text(str(exc))}",
            exc_info=True,
            event="artifact.follow_up.enqueue_failed",
            data={"job_id": job_id, "operation": operation},
        )
        raise
    return job_id


async def enqueue_artifact_action_follow_up_job(
    *,
    conversation_id: str,
    user_id: str,
    artifact_id: str,
    artifact_type: str,
    label: str,
    action_name: str,
    event_id: str,
    artifact_action_part_id: str,
    summary: dict[str, Any],
    seed_part_id: str,
    knowledge_base_scope: KnowledgeBaseScopeProjection | None = None,
    model_policy_overlay: RuntimeModelPolicyOverlay | None,
    runtime_scope_snapshot: RuntimeScopeSnapshot | None,
    budget_context: BudgetContext,
) -> str:
    """Durably enqueue the long-running root-agent follow-up for an artifact action."""
    return await _enqueue_artifact_goal_job(
        operation=ARTIFACT_ACTION_FOLLOW_UP_OPERATION,
        job_id=artifact_action_follow_up_job_id(artifact_id=artifact_id, action_name=action_name, event_id=event_id),
        user_id=user_id,
        config={
            "conversation_id": conversation_id,
            "artifact_id": artifact_id,
            "artifact_type": artifact_type,
            "label": label,
            "action_name": action_name,
            "event_id": event_id,
            ARTIFACT_ACTION_PART_ID_PAYLOAD_KEY: artifact_action_part_id,
            "summary": summary,
            "seed_part_id": seed_part_id,
        },
        knowledge_base_scope=knowledge_base_scope,
        model_policy_overlay=model_policy_overlay,
        runtime_scope_snapshot=runtime_scope_snapshot,
        budget_context=budget_context,
    )


async def enqueue_goal_progress_after_artifact_action_job(
    *,
    conversation_id: str,
    user_id: str,
    artifact_action_part_id: str,
    knowledge_base_scope: KnowledgeBaseScopeProjection | None = None,
    model_policy_overlay: RuntimeModelPolicyOverlay | None,
    runtime_scope_snapshot: RuntimeScopeSnapshot | None,
    budget_context: BudgetContext,
) -> str:
    """Durably enqueue goal progress after a persisted artifact action."""
    return await _enqueue_artifact_goal_job(
        operation=GOAL_PROGRESS_AFTER_ARTIFACT_ACTION_OPERATION,
        job_id=goal_progress_after_artifact_action_job_id(
            conversation_id=conversation_id, artifact_action_part_id=artifact_action_part_id
        ),
        user_id=user_id,
        config={"conversation_id": conversation_id, ARTIFACT_ACTION_PART_ID_PAYLOAD_KEY: artifact_action_part_id},
        knowledge_base_scope=knowledge_base_scope,
        model_policy_overlay=model_policy_overlay,
        runtime_scope_snapshot=runtime_scope_snapshot,
        budget_context=budget_context,
    )


def build_artifact_action_follow_up_prompt(
    *,
    artifact_id: str,
    artifact_type: str,
    label: str,
    action_name: str,
    event_id: str,
    artifact_action_part_id: str,
    summary: dict[str, Any],
) -> str:
    """Build the synthetic user prompt that wakes the agent after an action."""
    summary_json = json.dumps(summary, ensure_ascii=False, indent=2, default=str)
    return (
        "The user just interacted with an artifact, and this action is configured "
        "to trigger an immediate follow-up response.\n\n"
        f"Artifact: {label} ({artifact_type})\n"
        f"Artifact ID: {artifact_id}\n"
        f"Action: {action_name}\n"
        f"Event ID: {event_id}\n"
        f"Recorded context part ID: {artifact_action_part_id}\n\n"
        "Action summary JSON:\n"
        f"{summary_json}\n\n"
        "Respond naturally to the user's action. If this was a selection, continue "
        "from the selected option. Do not mention internal IDs unless they are useful "
        "to the user. If an active goal is present and this action changes real-world "
        "state, continue from the goal context. When success depends on another "
        "person, system, or time window, request a durable goal continuation instead "
        "of asking the user what to do next."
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
            memory_enabled=await load_follow_up_memory_enabled(conversation_id, run_user_id),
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
            run_on_duplicate_seed=True,
            run_kwargs={"request_context": request_context},
        )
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
    elif goal_context is not None and not result.skipped and result.root_call_id is not None:
        await _review_goal_after_artifact_follow_up(
            goal_context.snapshot,
            root_call_id=result.root_call_id,
        )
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
    except GoalBackgroundRunInFlightError:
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


async def _review_goal_after_artifact_follow_up(
    snapshot: GoalSnapshot,
    *,
    root_call_id: str,
) -> GoalSnapshot | None:
    await review_goal_turn_best_effort(
        conversation_id=snapshot.goal.conversation_id,
        root_call_id=root_call_id,
        goal_id=snapshot.goal.id,
        expected_goal_version=snapshot.goal.version,
    )
    return await enforce_goal_turn_contract(snapshot.goal.id, root_call_id)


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
    "ArtifactActionFollowUp",
    "ARTIFACT_ACTION_FOLLOW_UP_OPERATION",
    "GOAL_PROGRESS_AFTER_ARTIFACT_ACTION_OPERATION",
    "KNOWLEDGE_BASE_SCOPE_PAYLOAD_KEY",
    "artifact_action_follow_up_call_id",
    "artifact_action_follow_up_job_id",
    "artifact_action_follow_up_display",
    "artifact_action_follow_up_part_id",
    "build_artifact_action_follow_up_prompt",
    "enqueue_artifact_action_follow_up_job",
    "enqueue_goal_progress_after_artifact_action_job",
    "goal_progress_after_artifact_action_job_id",
    "record_artifact_goal_progress_busy_failure",
    "trigger_artifact_action_follow_up",
    "trigger_goal_progress_after_artifact_action",
]
