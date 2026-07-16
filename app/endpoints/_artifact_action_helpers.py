"""Shared helpers for artifact action endpoints."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
import json
from typing import Any

from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials

from app.endpoints.request_context import set_request_tool_context
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.artifacts.context_writer import build_artifact_action_event_payload
from framework.artifacts.follow_up import ARTIFACT_ACTION_PART_ID_PAYLOAD_KEY
from framework.database.base import ArtifactData
from framework.logging.enhanced_logger import get_logger
from framework.observability.metrics import safe_increment
from framework.services.artifact_service import ArtifactService
from framework.services.outbox_handlers import HANDLER_GOAL_PROGRESS_AFTER_ARTIFACT_ACTION
from framework.services.outbox_service import enqueue_outbox

RequireArtifact = Callable[[str], Awaitable[ArtifactData]]
logger = get_logger()


class InvalidBackendPayload(ValueError):
    """Raised when an artifact action backend returns a malformed payload."""


def backend_action_event(
    *,
    artifact: ArtifactData,
    label: str,
    action_name: str,
    summary: dict[str, Any],
) -> dict[str, Any]:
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
    delta: dict[str, Any],
    expected_state: dict[str, Any],
    conflict_detail: str,
    system_events: tuple[dict[str, Any], ...] = (),
) -> None:
    update_result = await ArtifactService.update_artifact_state_and_record_action_events_if_matches(
        artifact_id,
        delta,
        expected_state,
        system_events=system_events,
    )
    updated_artifact, _previous, updated = update_result
    if updated_artifact is None:
        raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")
    if not updated:
        raise HTTPException(status_code=409, detail=conflict_detail)


async def queue_goal_progress_after_artifact_action(
    *,
    conversation_id: str,
    user_id: str,
    artifact_action_part_id: str,
) -> None:
    """Durably queue goal continuation for one persisted artifact action event."""
    await enqueue_outbox(
        HANDLER_GOAL_PROGRESS_AFTER_ARTIFACT_ACTION,
        {
            "conversation_id": conversation_id,
            "user_id": user_id,
            ARTIFACT_ACTION_PART_ID_PAYLOAD_KEY: artifact_action_part_id,
        },
    )


async def try_queue_goal_progress_after_artifact_action(
    *,
    conversation_id: str,
    user_id: str,
    artifact_action_part_id: str,
    source: str,
) -> None:
    """Keep a committed artifact action successful when its follow-up enqueue fails."""
    try:
        await queue_goal_progress_after_artifact_action(
            conversation_id=conversation_id,
            user_id=user_id,
            artifact_action_part_id=artifact_action_part_id,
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
    action_events: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    current_user: AuthenticatedPrincipal,
    credentials: HTTPAuthorizationCredentials | None,
    source: str,
) -> None:
    """Queue goal continuation for every state-derived artifact action event."""
    if not action_events:
        return

    try:
        await set_request_tool_context(current_user=current_user, credentials=credentials)
    except Exception:  # noqa: BLE001 - goal continuation is a post-commit side effect.
        logger.warning(
            "Failed to establish request context for artifact goal progress; artifact action already committed.",
            event="artifact.goal_progress.context_failed",
            data={"conversation_id": conversation_id, "source": source},
            exc_info=True,
        )
        safe_increment("artifact.goal_progress.context_failed", tags=[f"source:{source}"])
        return
    for event in action_events:
        await try_queue_goal_progress_after_artifact_action(
            conversation_id=conversation_id,
            user_id=current_user.user_id,
            artifact_action_part_id=str(event["part_id"]),
            source=source,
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
