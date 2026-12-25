"""Convert persisted records and apply validated updates to ORM rows."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any, cast as typing_cast

from agentflow_core.database.base import (
    ArtifactData,
    ArtifactDraftData,
    ConversationAttentionStatus,
    ConversationContextRefData,
    ConversationData,
    ConversationGrantAccessLevel,
    ConversationMarkerData,
    ConversationMarkerKind,
    ConversationMarkerSourceType,
    ConversationMarkerState,
    ConversationOriginType,
    ConversationRunStatus,
)
from agentflow_core.database.migration_models import (
    ArtifactInstance,
    Conversation,
    ConversationContextRef,
    ConversationMarker,
)

# SQLAlchemy reserves ``metadata``: ORM models store it as ``extra_metadata``, and this map translates.
FIELD_TO_COLUMN: dict[str, str] = {"metadata": "extra_metadata"}


def apply_updates(
    db_obj: Any,
    updates: Mapping[str, object],
    *,
    skip_keys: set[str] | None = None,
    skip_none: bool = False,
    allow_none_keys: set[str] | None = None,
) -> None:
    """Apply a dict of updates to a SQLAlchemy model, mapping field names to column names."""
    allowed_none = allow_none_keys or set()
    for key, value in updates.items():
        if skip_keys and key in skip_keys:
            continue
        if skip_none and value is None and key not in allowed_none:
            continue
        column = FIELD_TO_COLUMN.get(key, key)
        if not hasattr(db_obj, column):
            raise ValueError(f"Unknown update field {key!r} for {type(db_obj).__name__}")
        setattr(db_obj, column, value)


def artifact_to_data(db_artifact: ArtifactInstance) -> ArtifactData:
    return ArtifactData(
        id=db_artifact.id,
        conversation_id=db_artifact.conversation_id,
        artifact_type=db_artifact.artifact_type,
        content=db_artifact.content,
        state=db_artifact.state,
        created_by_part_id=db_artifact.created_by_part_id,
        updated_by_part_id=db_artifact.updated_by_part_id,
        created_at=db_artifact.created_at,
        updated_at=db_artifact.updated_at,
        draft=(
            ArtifactDraftData(
                owner_call_id=db_artifact.draft_owner_call_id,
                publisher_call_id=db_artifact.draft_publisher_call_id,
                of_artifact_id=db_artifact.draft_of_artifact_id,
                base_content_hash=db_artifact.draft_base_content_hash,
            )
            if db_artifact.draft_owner_call_id is not None
            else None
        ),
    )


# Helper methods to convert SQLAlchemy models to data classes
def conversation_to_data(
    db_conversation: Conversation,
    *,
    has_active_generation: bool = False,
    message_count: int | None = None,
    attention_status: str | None = None,
    active_goal_attention_since: datetime | None = None,
    last_read_at: datetime | None = None,
    access_level: str | None = None,
    has_positive_feedback: bool = False,
    has_negative_feedback: bool = False,
    latest_run_status: str | None = None,
) -> ConversationData:
    return ConversationData(
        id=db_conversation.id,
        owner_user_id=db_conversation.owner_user_id,
        title=db_conversation.title,
        agent_id=db_conversation.agent_id,
        metadata=db_conversation.extra_metadata,
        origin_type=typing_cast(ConversationOriginType, db_conversation.origin_type),
        origin_id=db_conversation.origin_id,
        origin_metadata=db_conversation.origin_metadata,
        scope_partition_key=db_conversation.scope_partition_key,
        creation_scope=db_conversation.creation_scope,
        last_read_at=last_read_at,
        last_message_at=db_conversation.last_message_at,
        created_at=db_conversation.created_at,
        updated_at=db_conversation.updated_at,
        archived_at=db_conversation.archived_at,
        replay_version=db_conversation.replay_version,
        append_seq=db_conversation.append_seq,
        structural_version=db_conversation.structural_version,
        has_active_generation=has_active_generation,
        message_count=message_count,
        attention_status=typing_cast(ConversationAttentionStatus | None, attention_status),
        active_goal_attention_since=active_goal_attention_since,
        access_level=typing_cast(ConversationGrantAccessLevel | None, access_level),
        has_positive_feedback=has_positive_feedback,
        has_negative_feedback=has_negative_feedback,
        latest_run_status=typing_cast(ConversationRunStatus | None, latest_run_status),
    )


def conversation_context_ref_to_data(db_ref: ConversationContextRef) -> ConversationContextRefData:
    return ConversationContextRefData(
        id=db_ref.id,
        conversation_id=db_ref.conversation_id,
        ref_system=db_ref.ref_system,
        ref_type=db_ref.ref_type,
        ref_id=db_ref.ref_id,
        relationship=db_ref.relationship,
        label=db_ref.label,
        metadata=db_ref.extra_metadata,
        created_at=db_ref.created_at,
        updated_at=db_ref.updated_at,
    )


def conversation_marker_to_data(db_marker: ConversationMarker) -> ConversationMarkerData:
    return ConversationMarkerData(
        id=db_marker.id,
        conversation_id=db_marker.conversation_id,
        user_id=db_marker.user_id,
        kind=typing_cast(ConversationMarkerKind, db_marker.kind),
        state=typing_cast(ConversationMarkerState, db_marker.state),
        source_type=typing_cast(ConversationMarkerSourceType | None, db_marker.source_type),
        source_id=db_marker.source_id,
        value=db_marker.value,
        created_at=db_marker.created_at,
        updated_at=db_marker.updated_at,
        resolved_at=db_marker.resolved_at,
    )
