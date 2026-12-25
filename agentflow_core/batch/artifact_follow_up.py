"""Enqueue artifact follow-ups in the transaction that records the action."""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.artifacts.follow_up import (
    ARTIFACT_ACTION_FOLLOW_UP_OPERATION,
    ARTIFACT_ACTION_PART_ID_PAYLOAD_KEY,
    GOAL_PROGRESS_AFTER_ARTIFACT_ACTION_OPERATION,
    artifact_action_follow_up_job_id,
    goal_progress_after_artifact_action_job_id,
)
from agentflow_core.batch.job_store import create_job
from agentflow_core.database.connection import get_current_tenant
from agentflow_core.execution.model_policy_snapshot import RuntimeModelPolicyOverlay
from agentflow_core.execution.runtime_scope_snapshot import RuntimeScopeSnapshot
from agentflow_core.job_admission import JobMetadata
from agentflow_core.plugins.budget_context import BudgetContext
from agentflow_core.plugins.knowledge_scope import KNOWLEDGE_BASE_SCOPE_PAYLOAD_KEY, KnowledgeBaseScopeProjection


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
    session: AsyncSession,
) -> str:
    tenant_id = get_current_tenant()
    if not tenant_id:
        raise ValueError(f"{operation} job requires tenant context")
    if knowledge_base_scope is not None:
        config = {**config, KNOWLEDGE_BASE_SCOPE_PAYLOAD_KEY: knowledge_base_scope.to_payload()}
    metadata = JobMetadata(
        operation=operation,
        config=config,
        budget_context=budget_context.model_dump(mode="json", by_alias=True),
        model_policy_overlay=model_policy_overlay,
        runtime_scope_snapshot=runtime_scope_snapshot,
    )
    try:
        await create_job(job_id, user_id, [], metadata, session=session)
    except Exception as exc:
        exc.add_note(f"Failed to enqueue artifact goal batch job {job_id} (operation={operation})")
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
    session: AsyncSession,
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
        session=session,
    )


__all__ = ["enqueue_artifact_action_follow_up_job", "enqueue_goal_progress_after_artifact_action_job"]


async def enqueue_goal_progress_after_artifact_action_job(
    *,
    conversation_id: str,
    user_id: str,
    artifact_action_part_id: str,
    knowledge_base_scope: KnowledgeBaseScopeProjection | None = None,
    model_policy_overlay: RuntimeModelPolicyOverlay | None,
    runtime_scope_snapshot: RuntimeScopeSnapshot | None,
    budget_context: BudgetContext,
    session: AsyncSession,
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
        session=session,
    )
