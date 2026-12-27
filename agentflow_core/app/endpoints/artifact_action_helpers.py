"""Shared helpers for artifact action endpoints."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
import json

from agentflow_core.app.api_errors import ApiError
from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.artifacts.context_writer import ArtifactSystemEventPayload, build_artifact_action_event_payload
from agentflow_core.database.base import ArtifactData
from agentflow_core.error_codes import ErrorCode
from agentflow_core.observability.enhanced_logger import get_logger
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


__all__ = [
    "InvalidBackendPayload",
    "RequireArtifact",
    "apply_artifact_state_delta_if_matches",
    "backend_action_event",
]
