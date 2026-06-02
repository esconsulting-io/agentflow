"""Shared helpers for artifact action endpoints."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
import json
from typing import Any

from fastapi import HTTPException

from framework.artifacts.context_writer import build_artifact_action_event_payload
from framework.database.base import ArtifactData
from framework.services.artifact_service import ArtifactService

RequireArtifact = Callable[[str], Awaitable[ArtifactData]]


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


__all__ = [
    "InvalidBackendPayload",
    "RequireArtifact",
    "apply_artifact_state_delta_if_matches",
    "backend_action_event",
]
