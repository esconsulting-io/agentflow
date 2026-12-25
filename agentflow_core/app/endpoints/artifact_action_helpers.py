"""Shared helpers for artifact action endpoints."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
import json
from typing import Any

from fastapi import Request
from fastapi.security import HTTPAuthorizationCredentials

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.endpoints.execution_principal import get_execution_principal
from agentflow_core.app.endpoints.knowledge_base_scope import bind_knowledge_base_scope_authority
from agentflow_core.app.endpoints.request_context import set_request_tool_context
from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.artifacts.context_writer import ArtifactSystemEventPayload, build_artifact_action_event_payload
from agentflow_core.artifacts.follow_up import ARTIFACT_ACTION_PART_ID_PAYLOAD_KEY
from agentflow_core.context.tool_context import get_knowledge_base_scope
from agentflow_core.database.base import ArtifactData
from agentflow_core.database.outbox_contract import HANDLER_GOAL_PROGRESS_AFTER_ARTIFACT_ACTION
from agentflow_core.error_codes import ErrorCode
from agentflow_core.execution.model_policy_snapshot import RuntimeModelPolicyOverlay
from agentflow_core.execution.runtime_scope_snapshot import capture_current_runtime_scope_snapshot
from agentflow_core.execution.scoped_runtime import runtime_model_policy_overlay
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.metrics import safe_increment
from agentflow_core.outbox_service import enqueue_outbox
from agentflow_core.plugins.budget_context import BudgetContext
from agentflow_core.plugins.knowledge_scope import KNOWLEDGE_BASE_SCOPE_PAYLOAD_KEY, KnowledgeBaseScopeProjection
from agentflow_core.utils.json_types import JsonObject

RequireArtifact = Callable[[str], Awaitable[ArtifactData]]


async def require_artifact(artifact_id: str) -> ArtifactData:
    artifact = await ArtifactService.get_artifact(artifact_id)
    if artifact is None:
        raise ApiError(404, ErrorCode.ARTIFACT_NOT_FOUND, f"Artifact {artifact_id} not found")
    return artifact


logger = get_logger()


class InvalidBackendPayload(ValueError):
    """Raised when an artifact action backend returns a malformed payload."""


def backend_action_event(
    *,
    artifact: ArtifactData,
    label: str,
    action_name: str,
    summary: Mapping[str, object],
) -> ArtifactSystemEventPayload:
    return build_artifact_action_event_payload(
        artifact_id=artifact.id,
        artifact_type=artifact.artifact_type,
        label=label,
        action_name=action_name,
        timestamp=None,
        summary=json.dumps(summary, ensure_ascii=False, default=str),
    )


async def apply_artifact_state_delta_if_matches(
    *,
    artifact_id: str,
    delta: JsonObject,
    expected_state: JsonObject,
    conflict_detail: str,
    system_events: tuple[ArtifactSystemEventPayload, ...] = (),
) -> None:
    update_result = await ArtifactService.update_artifact_state_and_record_action_events_if_matches(
        artifact_id,
        delta,
        expected_state,
        system_events=system_events,
    )
    updated_artifact, _previous, updated = update_result
    if updated_artifact is None:
        raise ApiError(404, ErrorCode.ARTIFACT_NOT_FOUND, f"Artifact {artifact_id} not found")
    if not updated:
        raise ApiError(409, ErrorCode.ARTIFACT_CONTENT_CONFLICT, conflict_detail)


async def queue_goal_progress_after_artifact_action(
    *,
    conversation_id: str,
    user_id: str,
    artifact_action_part_id: str,
    knowledge_base_scope: KnowledgeBaseScopeProjection | None = None,
    model_policy_overlay: RuntimeModelPolicyOverlay | None,
    budget_context: BudgetContext,
) -> None:
    """Durably queue goal continuation for one persisted artifact action event."""
    payload: dict[str, Any] = {
        "conversation_id": conversation_id,
        "user_id": user_id,
        ARTIFACT_ACTION_PART_ID_PAYLOAD_KEY: artifact_action_part_id,
    }
    if knowledge_base_scope is not None:
        payload[KNOWLEDGE_BASE_SCOPE_PAYLOAD_KEY] = knowledge_base_scope.to_payload()
    payload["model_policy_overlay"] = model_policy_overlay.to_payload() if model_policy_overlay is not None else None
    runtime_scope_snapshot = capture_current_runtime_scope_snapshot()
    payload["runtime_scope_snapshot"] = (
        runtime_scope_snapshot.to_payload() if runtime_scope_snapshot is not None else None
    )
    payload["budget_context"] = budget_context.model_dump(mode="json", by_alias=True)
    await enqueue_outbox(
        HANDLER_GOAL_PROGRESS_AFTER_ARTIFACT_ACTION,
        payload,
    )


async def try_queue_goal_progress_after_artifact_action(
    *,
    conversation_id: str,
    user_id: str,
    artifact_action_part_id: str,
    source: str,
    knowledge_base_scope: KnowledgeBaseScopeProjection | None = None,
    model_policy_overlay: RuntimeModelPolicyOverlay | None,
    budget_context: BudgetContext | None,
) -> None:
    """Keep a committed artifact action successful when its follow-up enqueue fails."""
    try:
        if budget_context is None:  # logged below like the AttributeError it used to raise
            raise ValueError("Artifact goal progress requires the caller's trusted budget context")
        queue_kwargs: dict[str, Any] = {}
        if knowledge_base_scope is not None:
            queue_kwargs["knowledge_base_scope"] = knowledge_base_scope
        queue_kwargs["model_policy_overlay"] = model_policy_overlay
        queue_kwargs["budget_context"] = budget_context
        await queue_goal_progress_after_artifact_action(
            conversation_id=conversation_id,
            user_id=user_id,
            artifact_action_part_id=artifact_action_part_id,
            **queue_kwargs,
        )
    except Exception:  # noqa: BLE001 - the primary artifact transition is already committed.
        logger.warning(
            "Failed to queue goal progress after artifact action; artifact action already committed.",
            event="artifact.goal_progress.enqueue_failed",
            data={
                "conversation_id": conversation_id,
                ARTIFACT_ACTION_PART_ID_PAYLOAD_KEY: artifact_action_part_id,
                "source": source,
            },
            exc_info=True,
        )
        safe_increment("artifact.goal_progress.enqueue_failed", tags=[f"source:{source}"])


async def queue_goal_progress_for_artifact_state_actions(
    *,
    conversation_id: str,
    action_events: Sequence[Mapping[str, object]],
    current_user: AuthenticatedPrincipal,
    credentials: HTTPAuthorizationCredentials | None,
    source: str,
    http_request: Request | None = None,
    context_already_prepared: bool = False,
) -> None:
    """Queue goal continuation for every state-derived artifact action event."""
    if not action_events:
        return

    knowledge_base_scope = get_knowledge_base_scope()
    if not context_already_prepared:
        try:
            if http_request is not None:
                current_user = await get_execution_principal(http_request, current_user)
            await set_request_tool_context(current_user=current_user, credentials=credentials)
            if http_request is not None:
                await bind_knowledge_base_scope_authority(http_request, current_user)
                knowledge_base_scope = get_knowledge_base_scope()
        except Exception:  # noqa: BLE001 - goal continuation is a post-commit side effect.
            logger.warning(
                "Failed to establish request context for artifact goal progress; artifact action already committed.",
                event="artifact.goal_progress.context_failed",
                data={"conversation_id": conversation_id, "source": source},
                exc_info=True,
            )
            safe_increment("artifact.goal_progress.context_failed", tags=[f"source:{source}"])
            return
    model_policy_overlay = runtime_model_policy_overlay(current_user)
    budget_context = current_user.runtime_budget_context
    if budget_context is None:
        raise ValueError("Artifact goal progress requires the caller's trusted budget context")
    for event in action_events:
        queue_kwargs: dict[str, Any] = {}
        if knowledge_base_scope is not None:
            queue_kwargs["knowledge_base_scope"] = knowledge_base_scope
        queue_kwargs["model_policy_overlay"] = model_policy_overlay
        queue_kwargs["budget_context"] = budget_context
        await try_queue_goal_progress_after_artifact_action(
            conversation_id=conversation_id,
            user_id=current_user.user_id,
            artifact_action_part_id=str(event["part_id"]),
            source=source,
            **queue_kwargs,
        )


__all__ = [
    "InvalidBackendPayload",
    "RequireArtifact",
    "apply_artifact_state_delta_if_matches",
    "backend_action_event",
    "queue_goal_progress_after_artifact_action",
    "queue_goal_progress_for_artifact_state_actions",
    "try_queue_goal_progress_after_artifact_action",
]
