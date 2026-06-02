"""Shared artifact helpers for panel-style model deliberation tools."""

from __future__ import annotations

from typing import Any

from framework.artifacts.progress import artifact_result_delta_payload
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text
from framework.services.artifact_service import ArtifactService
from framework.tools.progress import ArtifactProgress

logger = get_logger()


def model_panel_progress(artifact_type: str, artifact_id: str, phase: str, **extra: Any) -> ArtifactProgress:
    """Build an ``ArtifactProgress`` delta that preserves the visible status line."""
    status = extra.get("status_label")
    return ArtifactProgress(
        artifact_id=artifact_id,
        artifact_type=artifact_type,
        phase=phase,
        status=status,
        **extra,
    )


def model_panel_result_delta(
    artifact_type: str,
    artifact_id: str,
    content: dict[str, Any],
    *,
    state: dict[str, Any],
    artifact: Any | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """Build an artifact delta, falling back to the minimal payload if preview enrichment fails."""
    payload_extra = dict(extra)
    conversation_id = payload_extra.pop("conversation_id", None)
    payload = artifact_result_delta_payload(
        artifact=artifact,
        artifact_id=artifact_id,
        artifact_type=artifact_type,
        conversation_id=conversation_id,
        content=content,
        state=state,
        **payload_extra,
    )
    if payload is not None:
        return payload
    fallback = {
        "type": "artifact_result_delta",
        "artifact_id": artifact_id,
        "artifact_type": artifact_type,
        "content": content,
        "state": state,
        **payload_extra,
    }
    if conversation_id:
        fallback["conversation_id"] = conversation_id
    return fallback


async def update_model_panel_artifact(
    artifact_id: str,
    content: dict[str, Any],
    message_id: str,
    *,
    event_prefix: str,
    artifact_label: str,
) -> Any:
    try:
        return await ArtifactService.update_artifact_content(
            artifact_id=artifact_id,
            content=content,
            updated_by_part_id=message_id,
        )
    except (ValueError, TypeError, RuntimeError) as e:
        logger.warning(
            f"Failed to update {artifact_label} artifact",
            event=f"{event_prefix}.artifact_update_failed",
            data={"artifact_id": artifact_id, "error": redact_text(str(e))},
        )
    return None


async def mark_model_panel_complete(
    artifact_id: str,
    content: dict[str, Any],
    message_id: str,
    *,
    event_prefix: str,
    artifact_label: str,
) -> Any:
    artifact = await update_model_panel_artifact(
        artifact_id,
        content,
        message_id,
        event_prefix=event_prefix,
        artifact_label=artifact_label,
    )
    try:
        state_artifact = await ArtifactService.update_artifact_state(
            artifact_id=artifact_id,
            state={"stream_status": "complete"},
        )
        return state_artifact or artifact
    except (ValueError, TypeError, RuntimeError) as e:
        logger.warning(
            f"Failed to mark {artifact_label} artifact complete",
            event=f"{event_prefix}.artifact_state_failed",
            data={"artifact_id": artifact_id, "error": redact_text(str(e))},
        )
    return artifact


async def mark_model_panel_state(
    artifact_id: str,
    content: dict[str, Any],
    message_id: str,
    *,
    stream_status: str,
    event_prefix: str,
    artifact_label: str,
) -> Any:
    """Persist content, then best-effort the artifact stream status."""
    artifact = await update_model_panel_artifact(
        artifact_id,
        content,
        message_id,
        event_prefix=event_prefix,
        artifact_label=artifact_label,
    )
    try:
        state_artifact = await ArtifactService.update_artifact_state(
            artifact_id=artifact_id,
            state={"stream_status": stream_status},
        )
        return state_artifact or artifact
    except (ValueError, TypeError, RuntimeError) as e:
        logger.warning(
            f"Failed to mark {artifact_label} artifact {stream_status}",
            event=f"{event_prefix}.artifact_state_failed",
            data={"artifact_id": artifact_id, "error": redact_text(str(e))},
        )
    return artifact
