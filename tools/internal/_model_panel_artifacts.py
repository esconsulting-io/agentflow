"""Shared artifact helpers for panel-style model deliberation tools."""

from __future__ import annotations

from typing import Any

from framework.artifacts.progress import artifact_result_delta_payload
from framework.services.artifact_service import ArtifactService
from framework.tools.progress import ArtifactProgress


def model_panel_progress(
    artifact_type: str,
    artifact_id: str,
    phase: str,
    *,
    status_label: str,
) -> ArtifactProgress:
    """Build an ``ArtifactProgress`` delta that preserves the visible status line."""
    return ArtifactProgress(
        artifact_id=artifact_id,
        artifact_type=artifact_type,
        phase=phase,
        status=status_label,
    )


def model_panel_result_delta(
    artifact_type: str,
    artifact_id: str,
    content: dict[str, Any],
    *,
    state: dict[str, Any],
    conversation_id: str,
    artifact: Any | None = None,
) -> dict[str, Any]:
    """Build an artifact result delta for live cache synchronization."""
    return artifact_result_delta_payload(
        artifact=artifact,
        artifact_id=artifact_id,
        artifact_type=artifact_type,
        conversation_id=conversation_id,
        content=content,
        state=state,
    )


async def update_model_panel_artifact(
    artifact_id: str,
    content: dict[str, Any],
    message_id: str,
) -> Any:
    artifact = await ArtifactService.update_artifact_content(
        artifact_id=artifact_id,
        content=content,
        updated_by_part_id=message_id,
    )
    if artifact is None:
        raise RuntimeError(f"Artifact {artifact_id} disappeared while updating content")
    return artifact


async def complete_model_panel_artifact(
    artifact_id: str,
    content: dict[str, Any],
    message_id: str,
) -> Any:
    """Persist a successful terminal artifact state or fail the tool."""
    return await mark_model_panel_state(
        artifact_id,
        content,
        message_id,
        stream_status="complete",
    )


async def mark_model_panel_state(
    artifact_id: str,
    content: dict[str, Any],
    message_id: str,
    *,
    stream_status: str,
) -> Any:
    """Persist terminal content and state or fail the tool."""
    await update_model_panel_artifact(artifact_id, content, message_id)
    artifact = await ArtifactService.update_artifact_state(
        artifact_id=artifact_id,
        state={"stream_status": stream_status},
    )
    if artifact is None:
        raise RuntimeError(f"Artifact {artifact_id} disappeared while marking it {stream_status}")
    return artifact
