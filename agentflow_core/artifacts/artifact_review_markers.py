"""Conversation marker projection for review-required artifacts."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
import uuid

from agentflow_core.artifacts import Artifact, get_artifact
from agentflow_core.artifacts.summarizers import get_summarizer
from agentflow_core.database.base import (
    ArtifactData,
    ArtifactReviewMarkerProjection,
    ArtifactReviewMarkerProjector,
    ConversationMarkerData,
)
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import exception_log_data
from agentflow_core.utils.datetime_utils import utc_now_aware

logger = get_logger()

_NEEDS_REVIEW_KIND = "needs_review"
_PENDING_STREAM_STATUSES = frozenset({"in_progress", "executing"})
_TERMINAL_UNUSABLE_STREAM_STATUSES = frozenset({"error", "cancelled"})
_UNUSABLE_STREAM_STATUSES = _PENDING_STREAM_STATUSES | _TERMINAL_UNUSABLE_STREAM_STATUSES


def review_marker_id(conversation_id: str, artifact_id: str) -> str:
    key = f"{conversation_id}:{_NEEDS_REVIEW_KIND}:{artifact_id}"
    return f"cm_{_NEEDS_REVIEW_KIND}_{uuid.uuid5(uuid.NAMESPACE_URL, key).hex[:24]}"


async def build_review_marker_projection(
    database: Any,
    artifact_type: str,
    *,
    allow_missing_resolved: bool = False,
) -> ArtifactReviewMarkerProjection:
    """Load the catalog version an artifact write must serialize against."""
    spec = await get_artifact(
        database,
        artifact_type,
        include_unavailable=True,
        include_archived=True,
    )
    if spec is None:
        raise RuntimeError(f"Artifact type {artifact_type!r} is missing from the catalog")
    return artifact_review_marker_projection(spec, allow_missing_resolved=allow_missing_resolved)


def artifact_review_marker_projection(
    spec: Artifact,
    *,
    allow_missing_resolved: bool = False,
) -> ArtifactReviewMarkerProjection:
    if spec.updated_at is None:
        raise RuntimeError(f"Artifact type {spec.name!r} is missing its catalog version")
    return ArtifactReviewMarkerProjection(
        artifact_type=spec.name,
        catalog_updated_at=spec.updated_at,
        review_resolves_on=frozenset(spec.review_resolves_on) if spec.requires_review else frozenset(),
        # Archival resolves pending review markers. Historical interaction state
        # must not reopen those markers after the catalog entry is archived.
        projector=review_marker_projector(spec, allow_missing_resolved=allow_missing_resolved)
        if spec.is_active
        else None,
    )


def review_marker_projector(
    spec: Artifact,
    *,
    allow_missing_resolved: bool = False,
) -> ArtifactReviewMarkerProjector | None:
    if not spec.requires_review:
        return None

    def project(
        artifact: ArtifactData,
        existing: ConversationMarkerData | None,
    ) -> ConversationMarkerData | None:
        # Historical interaction must not reopen review for a replaced version.
        if existing is not None and existing.state == "resolved" and "superseded_by_artifact_ids" in existing.value:
            return existing
        state = artifact.state
        stream_status = state.get("stream_status")
        if stream_status in _PENDING_STREAM_STATUSES:
            return existing
        if stream_status in _TERMINAL_UNUSABLE_STREAM_STATUSES:
            if existing is None or existing.state == "resolved":
                return existing
            now = utc_now_aware()
            return existing.model_copy(update={"state": "resolved", "updated_at": now, "resolved_at": now})

        review_resolved = any(state.get(action_name) is True for action_name in spec.review_resolves_on)
        if review_resolved and existing is not None:
            if existing.state == "resolved":
                return existing
            now = utc_now_aware()
            return existing.model_copy(update={"state": "resolved", "updated_at": now, "resolved_at": now})
        if review_resolved and not allow_missing_resolved:
            raise RuntimeError(f"Review marker projection missing for artifact_id={artifact.id!r}")

        if existing is not None and _marker_resolved_after_artifact_update(existing, artifact):
            return existing

        preview = _artifact_preview(spec.summarizer_name, artifact.content)
        value: dict[str, Any] = {
            "artifact_type": artifact.artifact_type,
            "label": spec.label,
            "reason": f"Review this {spec.label.lower()} before using it.",
            "review_resolves_on": list(spec.review_resolves_on),
        }
        if preview is not None:
            value["preview"] = preview
            title = preview.get("title")
            if isinstance(title, str) and title:
                value["title"] = title

        if (
            existing is not None
            and existing.state == "active"
            and existing.value == value
            and existing.resolved_at is None
        ):
            return existing

        now = utc_now_aware()
        return ConversationMarkerData(
            id=existing.id if existing is not None else review_marker_id(artifact.conversation_id, artifact.id),
            conversation_id=artifact.conversation_id,
            kind=_NEEDS_REVIEW_KIND,
            state="resolved" if review_resolved else "active",
            source_type="artifact",
            source_id=artifact.id,
            value=value,
            created_at=existing.created_at if existing is not None else now,
            updated_at=now,
            resolved_at=now if review_resolved else None,
        )

    return project


def _artifact_preview(summarizer_name: str | None, content: Any) -> dict[str, Any] | None:
    if not summarizer_name or not isinstance(content, dict):
        return None
    try:
        preview = get_summarizer(summarizer_name)(content)
    except Exception as e:  # noqa: BLE001 - preview is marker decoration only
        logger.warning(
            "Failed to summarize review artifact",
            exc_info=True,
            event="artifact.review.summarize_failed",
            data={"summarizer": summarizer_name, **exception_log_data(e)},
        )
        return None
    return preview if isinstance(preview, dict) else None


def _marker_resolved_after_artifact_update(
    marker: ConversationMarkerData,
    artifact: ArtifactData,
) -> bool:
    if marker.state != "resolved":
        return False
    resolved_at = marker.resolved_at
    updated_at = artifact.updated_at
    if not isinstance(resolved_at, datetime) or not isinstance(updated_at, datetime):
        return False
    return _utc_timestamp(resolved_at) >= _utc_timestamp(updated_at)


def _utc_timestamp(value: datetime) -> float:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.timestamp()
