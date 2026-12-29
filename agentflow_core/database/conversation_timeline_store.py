"""Canonical timeline reads use one lease; projection and decoding run after release."""

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel
from sqlalchemy import case, select

from agentflow_core.database import conversation_part_queries, conversation_run_store, row_mapping
from agentflow_core.database.attachment_store import AttachmentStore
from agentflow_core.database.base import (
    ConversationData,
    ConversationMarkerData,
    ConversationPartData,
    ConversationRunData,
    validate_conversation_grant_values,
)
from agentflow_core.database.conversation_grant_store import ConversationGrantStore
from agentflow_core.database.conversation_marker_store import ConversationMarkerStore
from agentflow_core.database.conversation_read_store import conversation_summary_columns
from agentflow_core.database.execution_metric_store import conversation_metrics_query
from agentflow_core.database.migration_models import (
    Attachment,
    Conversation,
    ConversationPart,
    ExecutionMetric,
)
from agentflow_core.utils.db_session import session_scope

# The part DTO fields are storage columns; avoid creating an ORM instance for every history row.
_TIMELINE_PART_COLUMNS = tuple(getattr(ConversationPart, name) for name in ConversationPartData.model_fields)


class TimelineMetric(BaseModel):
    id: str
    call_id: str
    conversation_id: str | None
    duration_ms: int | None
    custom_metrics: dict[str, Any] | None
    timestamp: datetime


class TimelineAttachment(BaseModel):
    id: str
    part_id: str | None
    filename: str
    file_type: str
    file_size: int
    metadata: dict[str, Any] | None


@dataclass(frozen=True)
class ConversationTimelineData:
    conversation: ConversationData
    metrics: list[TimelineMetric]
    attachments: list[TimelineAttachment]
    parts: list[ConversationPartData]
    markers: list[ConversationMarkerData]
    runs: list[ConversationRunData]


if TYPE_CHECKING:
    from agentflow_core.database.postgresql import PostgreSQLSessionPool


@dataclass(frozen=True, slots=True)
class ConversationTimelineStore:
    db: "PostgreSQLSessionPool"

    async def get_conversation_timeline_data(
        self,
        conversation_id: str,
        *,
        user_id: str,
        run_limit: int | None,
        require_user_grant: bool = True,
        scope_partition_key: str | None = None,
        scope_partition_keys: tuple[str, ...] | None = None,
    ) -> ConversationTimelineData | None:
        _, user_id, _ = validate_conversation_grant_values("user", user_id, "viewer", allow_owner_grant=True)
        conversation_query = select(Conversation, *conversation_summary_columns()).where(
            Conversation.id == conversation_id
        )
        if scope_partition_key is not None:
            conversation_query = conversation_query.where(Conversation.scope_partition_key == scope_partition_key)
        if scope_partition_keys is not None:
            conversation_query = conversation_query.where(Conversation.scope_partition_key.in_(scope_partition_keys))
        if require_user_grant:
            # Return the viewer's effective grant in the same snapshot as the timeline.
            # A tenant-wide read does not imply a personal grant.
            conversation_query = conversation_query.where(
                ConversationGrantStore.conversation_grant_exists(user_id=user_id, required_access_level="viewer")
            ).add_columns(
                case(
                    (
                        ConversationGrantStore.conversation_grant_exists(
                            user_id=user_id, required_access_level="owner"
                        ),
                        "owner",
                    ),
                    (
                        ConversationGrantStore.conversation_grant_exists(
                            user_id=user_id, required_access_level="editor"
                        ),
                        "editor",
                    ),
                    else_="viewer",
                )
            )
        # Owns its session: the snapshot isolation level must be set before the first statement.
        async with session_scope(self.db, None) as session:
            await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            conversation = (await session.execute(conversation_query)).one_or_none()
            if conversation is None:
                return None
            metrics = (
                (
                    await session.execute(
                        conversation_metrics_query(conversation_id).with_only_columns(
                            ExecutionMetric.id,
                            ExecutionMetric.call_id,
                            ExecutionMetric.conversation_id,
                            ExecutionMetric.duration_ms,
                            ExecutionMetric.custom_metrics,
                            ExecutionMetric.timestamp,
                        )
                    )
                )
                .mappings()
                .all()
            )
            attachments = (
                (
                    await session.execute(
                        AttachmentStore.conversation_attachments_query(conversation_id).with_only_columns(
                            Attachment.id,
                            Attachment.part_id,
                            Attachment.filename,
                            Attachment.file_type,
                            Attachment.file_size,
                            Attachment.extra_metadata.label("metadata"),
                        )
                    )
                )
                .mappings()
                .all()
            )
            part_rows = (
                await session.execute(
                    conversation_part_queries.conversation_parts_query(conversation_id).with_only_columns(
                        *_TIMELINE_PART_COLUMNS
                    )
                )
            ).all()
            parts = [ConversationPartData.model_validate(row._mapping) for row in part_rows]
            markers = (
                (
                    await session.execute(
                        ConversationMarkerStore(self.db).conversation_markers_query(
                            conversation_id,
                            user_id=user_id,
                            state="active",
                            limit=None,
                        )
                    )
                )
                .scalars()
                .all()
            )
            runs = (
                (
                    await session.execute(
                        conversation_run_store.conversation_runs_query(conversation_id, limit=run_limit)
                    )
                )
                .scalars()
                .all()
            )
            # Required trace hydration shares this snapshot; database failures must propagate to the caller.
            phase_payloads = await conversation_part_queries.get_trace_phase_payload_rows(session, parts)

        return ConversationTimelineData(
            conversation=row_mapping.conversation_to_data(
                conversation[0],
                latest_run_status=conversation[1],
                has_positive_feedback=conversation[2],
                has_negative_feedback=conversation[3],
                has_active_generation=conversation[4],
                access_level=conversation[5] if require_user_grant else None,
            ),
            metrics=[TimelineMetric.model_validate(row) for row in metrics],
            attachments=[TimelineAttachment.model_validate(row) for row in attachments],
            parts=conversation_part_queries.decode_trace_phase_payload_rows(parts, phase_payloads),
            markers=[row_mapping.conversation_marker_to_data(row) for row in markers],
            runs=[conversation_run_store.conversation_run_to_data(row) for row in runs],
        )
