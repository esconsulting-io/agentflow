"""Shared helpers for artifact action endpoints."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import HTTPException

from framework.database.base import ArtifactData
from framework.services.artifact_service import ArtifactService

RequireArtifact = Callable[[str], Awaitable[ArtifactData]]
WriteActionContext = Callable[[ArtifactData, dict[str, Any], dict[str, Any]], Awaitable[None]]


async def apply_artifact_state_delta(
    *,
    artifact_id: str,
    delta: dict[str, Any],
    write_action_context: WriteActionContext,
) -> None:
    updated_artifact, previous_state = await ArtifactService.update_artifact_state_with_previous(
        artifact_id,
        delta,
    )
    if updated_artifact is None:
        raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")
    await write_action_context(updated_artifact, previous_state, updated_artifact.state)


__all__ = [
    "RequireArtifact",
    "WriteActionContext",
    "apply_artifact_state_delta",
]
