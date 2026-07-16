"""Canonical HTTP response projection for persisted artifacts."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict

from framework.artifacts.preview import compute_artifact_preview
from framework.database.base import ArtifactData
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


class ArtifactResponse(BaseModel):
    """Complete artifact shape shared by reads, edits, and backend actions."""

    model_config = ConfigDict(extra="forbid")

    id: str
    conversation_id: str
    artifact_type: str
    content: dict[str, Any]
    state: dict[str, Any]
    preview: dict[str, Any] | None = None
    created_by_part_id: str | None = None
    updated_by_part_id: str | None = None
    created_at: str | None = None
    updated_at: str | None = None


def artifact_to_response(artifact: ArtifactData) -> ArtifactResponse:
    """Project one persisted artifact into the canonical API shape."""
    try:
        preview = compute_artifact_preview(artifact.artifact_type, artifact.content)
    except (ValueError, TypeError):
        logger.warning(
            f"Artifact preview computation failed for type={artifact.artifact_type!r}; "
            "returning response without preview.",
            event="artifact.preview.validation_failed",
            data={"artifact_id": artifact.id, "artifact_type": artifact.artifact_type},
            exc_info=True,
        )
        preview = None
    return ArtifactResponse(
        id=artifact.id,
        conversation_id=artifact.conversation_id,
        artifact_type=artifact.artifact_type,
        content=artifact.content,
        state=artifact.state,
        preview=preview,
        created_by_part_id=artifact.created_by_part_id,
        updated_by_part_id=artifact.updated_by_part_id,
        created_at=artifact.created_at.isoformat() if artifact.created_at else None,
        updated_at=artifact.updated_at.isoformat() if artifact.updated_at else None,
    )


__all__ = ["ArtifactResponse", "artifact_to_response"]
