"""Conversation marker projection for review-required artifacts."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
import uuid

from framework.artifacts import get_artifact, get_event_actions
from framework.artifacts.summarizers import get_summarizer
from framework.database.base import ArtifactData
from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger
from framework.services.conversation_service import ConversationService

logger = get_logger()

_NEEDS_REVIEW_KIND = "needs_review"
_PENDING_STREAM_STATUSES = frozenset({"in_progress", "executing"})
_TERMINAL_UNUSABLE_STREAM_STATUSES = frozenset({"error", "cancelled"})
_UNUSABLE_STREAM_STATUSES = _PENDING_STREAM_STATUSES | _TERMINAL_UNUSABLE_STREAM_STATUSES


def review_marker_id(conversation_id: str, artifact_id: str) -> str:
    key = f"{conversation_id}:{_NEEDS_REVIEW_KIND}:{artifact_id}"
    return f"cm_{_NEEDS_REVIEW_KIND}_{uuid.uuid5(uuid.NAMESPACE_URL, key).hex[:24]}"


async def sync_review_marker_for_artifact(artifact: ArtifactData | None) -> None:
    """Create/update/resolve the review marker for a persisted artifact instance."""
    if artifact is None:
        return
    try:
        await _sync_review_marker_for_artifact(artifact)
    except Exception as e:  # noqa: BLE001 - marker projection must not break artifact writes
        logger.warning(
            f"Failed to sync review marker for artifact_id={getattr(artifact, 'id', None)!r}: {e}",
            exc_info=True,
        )


async def resolve_review_marker_for_action(artifact: ArtifactData | None, action_name: str) -> None:
    """Resolve the review marker when an event-style artifact action completes review."""
    if artifact is None:
        return
    try:
        if action_name not in get_event_actions(artifact.artifact_type):
            return

        db = await get_database()
        spec = await get_artifact(db, artifact.artifact_type)
        if not spec or not spec.requires_review or action_name not in spec.review_resolves_on:
            return
        await ConversationService.resolve_marker(review_marker_id(artifact.conversation_id, artifact.id))
    except Exception as e:  # noqa: BLE001 - marker projection must not break artifact actions
        logger.warning(
            f"Failed to resolve review marker for artifact_id={getattr(artifact, 'id', None)!r} "
            f"action={action_name!r}: {e}",
            exc_info=True,
        )


async def _sync_review_marker_for_artifact(artifact: ArtifactData) -> None:
    state = artifact.state if isinstance(artifact.state, dict) else {}
    stream_status = state.get("stream_status")
    if isinstance(stream_status, str) and stream_status in _PENDING_STREAM_STATUSES:
        return
    if isinstance(stream_status, str) and stream_status in _TERMINAL_UNUSABLE_STREAM_STATUSES:
        await ConversationService.resolve_marker(review_marker_id(artifact.conversation_id, artifact.id))
        return

    db = await get_database()
    spec = await get_artifact(db, artifact.artifact_type)
    if not spec or not spec.requires_review:
        return

    marker_id = review_marker_id(artifact.conversation_id, artifact.id)
    if any(state.get(action_name) for action_name in spec.review_resolves_on):
        await ConversationService.resolve_marker(marker_id)
        return

    existing = await ConversationService.get_marker(marker_id)
    if existing is not None and _marker_resolved_after_artifact_update(existing, artifact):
        return

    preview = _artifact_preview(spec.summarizer_name, artifact.content)
    value: dict[str, Any] = {
        "artifact_type": artifact.artifact_type,
        "label": spec.label,
        "reason": f"Review this {spec.label.lower()} before using it.",
        "review_resolves_on": list(spec.review_resolves_on),
    }
    if isinstance(preview, dict):
        value["preview"] = preview
        title = preview.get("title")
        if isinstance(title, str) and title:
            value["title"] = title

    if existing is None:
        await ConversationService.create_marker(
            conversation_id=artifact.conversation_id,
            kind=_NEEDS_REVIEW_KIND,
            source_type="artifact",
            source_id=artifact.id,
            severity="warning",
            value=value,
            marker_id=marker_id,
        )
        return

    await ConversationService.update_marker(
        marker_id,
        state="active",
        severity="warning",
        value=value,
        clear_resolved_at=True,
    )


def _artifact_preview(summarizer_name: str | None, content: Any) -> dict[str, Any] | None:
    if not summarizer_name or not isinstance(content, dict):
        return None
    try:
        preview = get_summarizer(summarizer_name)(content)
    except Exception as e:  # noqa: BLE001 - preview is marker decoration only
        logger.warning(f"Failed to summarize review artifact {summarizer_name!r}: {e}", exc_info=True)
        return None
    return preview if isinstance(preview, dict) else None


def _marker_resolved_after_artifact_update(marker: Any, artifact: ArtifactData) -> bool:
    if getattr(marker, "state", None) != "resolved":
        return False
    resolved_at = getattr(marker, "resolved_at", None)
    updated_at = artifact.updated_at
    if not isinstance(resolved_at, datetime) or not isinstance(updated_at, datetime):
        return False
    return _utc_timestamp(resolved_at) >= _utc_timestamp(updated_at)


def _utc_timestamp(value: datetime) -> float:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.timestamp()
