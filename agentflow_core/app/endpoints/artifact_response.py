"""Canonical HTTP response projection for persisted artifacts."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from pydantic import BaseModel, ConfigDict

from agentflow_core.artifacts.catalog import get_artifact
from agentflow_core.artifacts.custom_renderer import is_generated_custom_artifact_type
from agentflow_core.artifacts.json_contract import canonical_json_hash
from agentflow_core.artifacts.preview import compute_artifact_preview
from agentflow_core.database.base import ArtifactData
from agentflow_core.database.connection import get_database
from agentflow_core.observability.enhanced_logger import get_logger

logger = get_logger()


class ArtifactResponse(BaseModel):
    """Complete artifact shape shared by reads, edits, and backend actions."""

    model_config = ConfigDict(extra="forbid")

    id: str
    conversation_id: str
    artifact_type: str
    content: dict[str, Any]
    content_hash: str
    state: dict[str, Any]
    preview: dict[str, Any] | None = None
    created_by_part_id: str | None = None
    updated_by_part_id: str | None = None
    created_at: str | None = None
    updated_at: str | None = None


async def artifact_to_response(
    artifact: ArtifactData, *, catalog_labels: dict[str, str] | None = None
) -> ArtifactResponse:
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
    if preview is None and is_generated_custom_artifact_type(artifact.artifact_type):
        labels = catalog_labels if catalog_labels is not None else {}
        if artifact.artifact_type not in labels:
            spec = await get_artifact(
                await get_database(), artifact.artifact_type, include_unavailable=True, include_archived=True
            )
            labels[artifact.artifact_type] = spec.label if spec is not None else "Custom Artifact"
        preview = {"title": labels[artifact.artifact_type]}
    return ArtifactResponse(
        id=artifact.id,
        conversation_id=artifact.conversation_id,
        artifact_type=artifact.artifact_type,
        content=artifact.content,
        content_hash=canonical_json_hash(artifact.content),
        state=artifact.state,
        preview=preview,
        created_by_part_id=artifact.created_by_part_id,
        updated_by_part_id=artifact.updated_by_part_id,
        created_at=artifact.created_at.isoformat() if artifact.created_at else None,
        updated_at=artifact.updated_at.isoformat() if artifact.updated_at else None,
    )


async def artifacts_to_responses(artifacts: Sequence[ArtifactData]) -> list[ArtifactResponse]:
    labels: dict[str, str] = {}
    return [await artifact_to_response(artifact, catalog_labels=labels) for artifact in artifacts]


__all__ = ["ArtifactResponse", "artifact_to_response", "artifacts_to_responses"]
