"""Canonical timeline reads use one lease; projection and decoding run after release."""

from dataclasses import dataclass

from sqlalchemy import exists, select

from framework.database.base import (
    CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES,
    AttachmentData,
    ConversationData,
    ConversationMarkerData,
    ConversationPartData,
    ConversationRunData,
    ExecutionMetricData,
    validate_conversation_grant_values,
)
from framework.database.migration_models import Conversation, ConversationRun


@dataclass(frozen=True)
class ConversationTimelineData:
    conversation: ConversationData
    metrics: list[ExecutionMetricData]
    attachments: list[AttachmentData]
    parts: list[ConversationPartData]
    markers: list[ConversationMarkerData]
    runs: list[ConversationRunData]


class _ConversationTimelineMixin:
    async def get_conversation_timeline_data(
        self,
        conversation_id: str,
        *,
        user_id: str,
        run_limit: int | None,
        require_user_grant: bool = True,
        scope_partition_key: str | None = None,
    ) -> ConversationTimelineData | None:
        _, user_id, _ = validate_conversation_grant_values("user", user_id, "viewer", allow_owner_grant=True)
        has_active_run = exists().where(
            ConversationRun.conversation_id == Conversation.id,
            ConversationRun.status.in_(CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES),
        )
        conversation_query = select(Conversation, has_active_run).where(Conversation.id == conversation_id)
        if scope_partition_key is not None:
            conversation_query = conversation_query.where(Conversation.scope_partition_key == scope_partition_key)
        if require_user_grant:
            conversation_query = conversation_query.where(
                self._conversation_grant_exists(user_id=user_id, required_access_level="viewer")
            )
        async with self.async_session_factory() as session:
            await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            conversation = (await session.execute(conversation_query)).one_or_none()
            if conversation is None:
                return None
            metrics = (await session.execute(self._conversation_metrics_query(conversation_id))).scalars().all()
            attachments = (await session.execute(self._conversation_attachments_query(conversation_id))).scalars().all()
            parts = (await session.execute(self._conversation_parts_query(conversation_id))).scalars().all()
            markers = (
                (
                    await session.execute(
                        self._conversation_markers_query(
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
                (await session.execute(self._conversation_runs_query(conversation_id, limit=run_limit))).scalars().all()
            )
            # Optional diagnostic lookup can fail without preventing the already-loaded timeline reads.
            phase_payloads = await self._get_trace_phase_payload_rows(session, parts)

        return ConversationTimelineData(
            conversation=self._conversation_to_data(conversation[0], has_active_generation=conversation[1]),
            metrics=[self._execution_metric_to_data(row) for row in metrics],
            attachments=[self._attachment_to_data(row) for row in attachments],
            parts=self._decode_trace_phase_payload_rows(
                [self._conversation_part_to_data(row) for row in parts],
                phase_payloads,
            ),
            markers=[self._conversation_marker_to_data(row) for row in markers],
            runs=[self._conversation_run_to_data(row) for row in runs],
        )
