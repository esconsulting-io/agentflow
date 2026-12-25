"""Durable queue lifecycle for Agent Lab recommendation attempts."""

from __future__ import annotations

import asyncio
import hashlib
from typing import Any
import uuid

from agentflow_core.agent_lab.conversations import is_agent_lab_session_conversation
from agentflow_core.batch.job_store import (
    create_job,
    fail_unfinished_job_if_stale,
    get_status,
    mark_completed,
    mark_failed,
    mark_processing,
    run_with_processing_lease,
)
from agentflow_core.context.tool_context import service_principal_context
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversations.system_events import SystemEventStore
from agentflow_core.execution.model_policy_snapshot import (
    RuntimeModelPolicyOverlay,
    require_runtime_model_policy_overlay,
    runtime_model_policy_overlay_scope,
)
from agentflow_core.execution.runtime_scope_snapshot import capture_current_runtime_scope_snapshot
from agentflow_core.job_admission import JobMetadata
from agentflow_core.models.agent_lab_recommendations import (
    AgentLabEvidenceSnapshot,
    AgentLabRecommendationProvenance,
    AgentLabRecommendationResult,
    AgentLabStoredProposal,
)
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins.budget_context import BudgetContext, budget_context_scope
from agentflow_core.security.redaction import redact_text
from agentflow_core.utils.json_types import JsonObject
from agentflow_core.workers.agent_lab_recommendations import (
    agent_lab_auto_state,
    recommend_agent_lab_configurations,
    update_agent_lab_auto_state,
)

RECOMMENDATION_OPERATION = "agent_lab_recommendation"
RECOMMENDATION_TIMEOUT_SECONDS = 120
logger = get_logger()


def recommendation_job_id(attempt_id: str) -> str:
    return f"{RECOMMENDATION_OPERATION}_{attempt_id}"


async def remove_agent_lab_recommendation_evidence(session_id: str, evidence_part_id: str, job_id: str) -> None:
    try:
        await ConversationService.mark_conversation_part_replaced(session_id, evidence_part_id)
    except Exception:  # noqa: BLE001 - cleanup must not change the job outcome.
        logger.exception(
            "Failed to remove Agent Lab recommendation evidence",
            data={"job_id": job_id, "session_id": session_id, "evidence_part_id": evidence_part_id},
            event="agent_lab.recommendation.evidence_remove_failed",
        )


async def expire_agent_lab_recommendation_if_stale(job_id: str) -> bool:
    if await fail_unfinished_job_if_stale(
        job_id=job_id,
        error="Recommendation generation timed out before completion",
        stale_after_seconds=RECOMMENDATION_TIMEOUT_SECONDS,
    ):
        return True

    job = await get_status(job_id)
    return job is None or job["status"] in {"completed", "failed", "cancelled"}


async def enqueue_agent_lab_recommendation(
    *,
    session_id: str,
    attempt_id: str,
    evidence_part_id: str,
    user_id: str,
    budget_context: BudgetContext,
    model_policy_overlay: RuntimeModelPolicyOverlay | None,
    analyst_model_id: str | None = None,
) -> str:
    job_id = recommendation_job_id(attempt_id)
    await create_job(
        job_id,
        user_id,
        [
            {
                "session_id": session_id,
                "attempt_id": attempt_id,
                "evidence_part_id": evidence_part_id,
            }
        ],
        JobMetadata(
            operation=RECOMMENDATION_OPERATION,
            budget_context=budget_context.model_dump(mode="json", by_alias=True),
            idempotency_key=f"{RECOMMENDATION_OPERATION}:{attempt_id}",
            model_policy_overlay=model_policy_overlay,
            runtime_scope_snapshot=capture_current_runtime_scope_snapshot(),
            config={
                "session_id": session_id,
                "attempt_id": attempt_id,
                "evidence_part_id": evidence_part_id,
                "requested_by_user_id": user_id,
                **({"analyst_model_id": analyst_model_id} if analyst_model_id is not None else {}),
            },
        ),
    )
    return job_id


async def process_agent_lab_recommendation_job(
    *,
    job_id: str,
    request_payload: JsonObject,
    tenant_id: str,
    budget_context: JsonObject | None = None,
) -> None:
    """Run one recommendation attempt and publish only if its attempt is current."""
    ownership = await mark_processing(job_id)
    if ownership is None:
        return

    session_id = request_payload.get("session_id")
    attempt_id = request_payload.get("attempt_id")
    evidence_part_id = request_payload.get("evidence_part_id")
    if (
        not isinstance(session_id, str)
        or not session_id
        or session_id != session_id.strip()
        or not isinstance(attempt_id, str)
        or not attempt_id
        or attempt_id != attempt_id.strip()
        or not isinstance(evidence_part_id, str)
        or not evidence_part_id
        or evidence_part_id != evidence_part_id.strip()
    ):
        await _finalize_failed_recommendation(
            ownership,
            session_id,
            attempt_id,
            "Recommendation job metadata is invalid",
            "Recommendation job metadata is invalid",
        )
        return

    try:
        conversation = await ConversationService.get_conversation(session_id)
        if conversation is None:
            raise ValueError("Agent Lab session not found")
        if not is_agent_lab_session_conversation(conversation):
            raise ValueError("Agent Lab experiment not found")
        auto = agent_lab_auto_state(conversation)
        if auto.attempt is None or auto.attempt.id != attempt_id or auto.attempt.job_id != job_id:
            await mark_completed(ownership)
            return
        evidence_part = await ConversationService.get_conversation_part(
            evidence_part_id,
            conversation_id=session_id,
        )
        if evidence_part is None or not isinstance(evidence_part.content, str):
            raise ValueError("Recommendation evidence is unavailable")
        snapshot = AgentLabEvidenceSnapshot.model_validate_json(evidence_part.content)

        funding = BudgetContext.model_validate(budget_context)
        overlay = require_runtime_model_policy_overlay(request_payload, owner="Agent Lab recommendation job")
        with (
            service_principal_context(tenant_id),
            budget_context_scope(funding),
            runtime_model_policy_overlay_scope(overlay),
        ):
            result: AgentLabRecommendationResult = await asyncio.wait_for(
                run_with_processing_lease(
                    recommend_agent_lab_configurations(
                        snapshot, tenant_id=tenant_id, analyst_model_id=request_payload.get("analyst_model_id")
                    ),
                    ownership,
                ),
                timeout=RECOMMENDATION_TIMEOUT_SECONDS,
            )

        if result.provenance is None:
            raise ValueError("Recommendation result has no retained analyst provenance")
        retained_bytes = evidence_part.content.encode()
        provenance = AgentLabRecommendationProvenance.model_validate(
            {
                **result.provenance.model_dump(),
                "evidence_part_id": evidence_part_id,
                "evidence_sha256": hashlib.sha256(retained_bytes).hexdigest(),
                "evidence_bytes": len(retained_bytes),
                "requested_by_user_id": request_payload.get("requested_by_user_id"),
            }
        )
        result = result.model_copy(update={"provenance": provenance})
        await SystemEventStore.add_system_event_part(
            conversation_id=session_id,
            part_id=f"labrec_result_{uuid.uuid4().hex}",
            content=result.model_dump_json(),
            extra_metadata={
                "agent_lab_event": "recommendation_result",
                "attempt_id": attempt_id,
                "job_id": job_id,
                "evidence_part_id": evidence_part_id,
                "show_in_history": False,
                "show_in_timeline": False,
                "ui_hidden": True,
            },
        )

        latest = await ConversationService.get_conversation(session_id)
        if latest is None:
            raise ValueError("Agent Lab session not found after recommendation")
        if not is_agent_lab_session_conversation(latest):
            raise ValueError("Agent Lab experiment no longer exists")
        latest_auto = agent_lab_auto_state(latest)
        if latest_auto.attempt is None or latest_auto.attempt.id != attempt_id:
            await mark_completed(ownership)
            return
        completed_auto = latest_auto.model_copy(
            update={
                "attempt": latest_auto.attempt.model_copy(
                    update={"status": "completed", "error": None, "provenance": provenance}
                ),
                "proposals": [
                    AgentLabStoredProposal(proposal=proposal, provenance=provenance) for proposal in result.proposals
                ],
            }
        )
        await update_agent_lab_auto_state(latest, completed_auto, expected_auto=latest_auto)
        await mark_completed(ownership)
    except asyncio.TimeoutError:
        await _finalize_failed_recommendation(
            ownership,
            session_id,
            attempt_id,
            "Recommendation generation timed out",
            "Recommendation generation timed out",
        )
    except Exception as exc:  # noqa: BLE001 - worker must expose a safe terminal state.
        logger.warning(
            "Agent Lab recommendation generation failed",
            event="agent_lab.recommendation.generation_failed",
            data={"session_id": session_id, "attempt_id": attempt_id, "error_type": type(exc).__name__},
            exc_info=True,
        )
        safe_error = redact_text(str(exc), max_chars=512)
        failure = safe_error or "Recommendation generation failed"
        await _finalize_failed_recommendation(
            ownership,
            session_id,
            attempt_id,
            failure,
            failure,
        )


async def _finalize_failed_recommendation(
    ownership: Any,
    session_id: Any,
    attempt_id: Any,
    attempt_error: str,
    job_error: str,
) -> None:
    try:
        if isinstance(session_id, str) and isinstance(attempt_id, str):
            await _fail_attempt(session_id, attempt_id, attempt_error)
    except Exception:  # noqa: BLE001 - preserve the original terminal job failure.
        logger.exception(
            "Failed to publish Agent Lab recommendation failure state",
            data={"job_id": ownership.job_id, "session_id": session_id, "attempt_id": attempt_id},
            event="agent_lab.recommendation.failure_publish_failed",
        )
    await mark_failed(ownership, job_error)


async def _fail_attempt(session_id: str, attempt_id: str, error: str) -> None:
    conversation = await ConversationService.get_conversation(session_id)
    if conversation is None or not is_agent_lab_session_conversation(conversation):
        return
    auto = agent_lab_auto_state(conversation)
    if auto.attempt is None or auto.attempt.id != attempt_id:
        return
    failed = auto.model_copy(
        update={
            "attempt": auto.attempt.model_copy(update={"status": "failed", "error": error}),
            "proposals": [],
        }
    )
    await update_agent_lab_auto_state(conversation, failed, expected_auto=auto)


__all__ = [
    "RECOMMENDATION_OPERATION",
    "RECOMMENDATION_TIMEOUT_SECONDS",
    "enqueue_agent_lab_recommendation",
    "expire_agent_lab_recommendation_if_stale",
    "remove_agent_lab_recommendation_evidence",
    "process_agent_lab_recommendation_job",
    "recommendation_job_id",
]
