"""Canonical timeline reads use one lease; projection and decoding run after release."""

from dataclasses import dataclass

from framework.database.base import (
    AttachmentData,
    ConversationMarkerData,
    ConversationPartData,
    ConversationRunData,
    ExecutionMetricData,
)


@dataclass(frozen=True)
class ConversationTimelineData:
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
    ) -> ConversationTimelineData:
        async with self.async_session_factory() as session:
            await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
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
            metrics=[self._execution_metric_to_data(row) for row in metrics],
            attachments=[self._attachment_to_data(row) for row in attachments],
            parts=self._decode_trace_phase_payload_rows(
                [self._conversation_part_to_data(row) for row in parts],
                phase_payloads,
            ),
            markers=[self._conversation_marker_to_data(row) for row in markers],
            runs=[self._conversation_run_to_data(row) for row in runs],
        )
