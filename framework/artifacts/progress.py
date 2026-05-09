"""Shared helpers for artifact-scoped live progress."""

from __future__ import annotations

from typing import Any

from framework.artifacts.defaults import ArtifactDefault, ArtifactProgressUpdate, get_artifact_default
from framework.tools.progress import ArtifactProgress


def _resolve_artifact_default(
    artifact_type: str | None = None,
    artifact_default: ArtifactDefault | None = None,
) -> ArtifactDefault | None:
    if artifact_default is not None:
        return artifact_default
    if not artifact_type:
        return None
    return get_artifact_default(artifact_type)


def artifact_uses_progress_stream(
    artifact_type: str | None = None,
    *,
    artifact_default: ArtifactDefault | None = None,
) -> bool:
    """Return True when an artifact type declares reusable progress copy."""
    resolved = _resolve_artifact_default(artifact_type, artifact_default)
    return bool(resolved and resolved.stream_progress and resolved.progress_updates)


def artifact_progress_update(
    artifact_type: str | None = None,
    *,
    index: int = 0,
    artifact_default: ArtifactDefault | None = None,
) -> ArtifactProgressUpdate | None:
    """Return a clamped progress update from an artifact's default metadata."""
    resolved = _resolve_artifact_default(artifact_type, artifact_default)
    if not artifact_uses_progress_stream(artifact_default=resolved):
        return None
    safe_index = max(0, min(index, len(resolved.progress_updates) - 1))
    return resolved.progress_updates[safe_index]


def artifact_progress_state(
    artifact_type: str | None = None,
    *,
    index: int = 0,
    artifact_default: ArtifactDefault | None = None,
) -> dict[str, str]:
    """Return the artifact state fields consumed by inline loading UIs."""
    update = artifact_progress_update(artifact_type, index=index, artifact_default=artifact_default)
    if update is None:
        return {}
    return {
        "progress_phase": update.phase,
        "status_label": update.status,
    }


def artifact_progress_payload(
    artifact_id: str,
    artifact_type: str | None = None,
    *,
    index: int = 0,
    artifact_default: ArtifactDefault | None = None,
    **extra: Any,
) -> dict[str, Any] | None:
    """Build an ``ArtifactProgress`` live-delta payload from artifact defaults."""
    resolved = _resolve_artifact_default(artifact_type, artifact_default)
    state = artifact_progress_state(artifact_type, index=index, artifact_default=resolved)
    if not resolved or not state:
        return None
    return ArtifactProgress(
        artifact_id=artifact_id,
        artifact_type=artifact_type or resolved.name,
        phase=state["progress_phase"],
        status=state["status_label"],
        status_label=state["status_label"],
        **extra,
    ).model_dump()
