"""Persist artifacts, drafts and their review projections in the same transaction."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, cast as typing_cast

from sqlalchemy import (
    CursorResult,
    delete,
    desc,
    func,
    select,
    text,
    tuple_,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from agentflow_core import outbox_service
from agentflow_core.artifacts.json_contract import canonical_json_hash, json_values_equal
from agentflow_core.artifacts.specs import normalize_artifact_state
from agentflow_core.database import conversation_part_queries, row_mapping
from agentflow_core.database.approval_dispatch_queries import foreground_dispatch_run_query
from agentflow_core.database.base import (
    ApprovalArtifactPersistenceProjection,
    ArtifactCatalogChangedError,
    ArtifactContentConflict,
    ArtifactData,
    ArtifactPersistenceProjection,
    ArtifactReviewMarkerProjection,
    ArtifactReviewMarkerProjector,
    ConversationMarkerData,
)
from agentflow_core.database.conversation_grant_store import ConversationGrantStore
from agentflow_core.database.conversation_stream_notifications import (
    notify_conversation_stream_changed,
)
from agentflow_core.database.legacy_offset import with_legacy_offset
from agentflow_core.database.migration_models import (
    ApprovalDispatchWait,
    ArtifactInstance,
    BatchJob,
    Conversation,
    ConversationMarker,
    ConversationRun,
    ForegroundApprovalCheckpoint,
)
from agentflow_core.database.response_write_fences import (
    fence_current_root_turn,
    lock_current_processing_claim_in_session,
    require_non_replay_writer,
)
from agentflow_core.exceptions import ArtifactActionEventLimitError, OptimisticLockError
from agentflow_core.models.approval_models import ApprovalStatus
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.utils.db_session import session_scope, write_scope
from agentflow_core.utils.json_types import JsonObject

if TYPE_CHECKING:
    from agentflow_core.database.postgresql import PostgreSQLSessionPool

logger = get_logger()


@dataclass
class ArtifactStore:
    db: PostgreSQLSessionPool

    # ArtifactInstance operations
    @staticmethod
    async def _lock_artifact_review_marker_projection(
        session: AsyncSession,
        projection: ArtifactPersistenceProjection,
        *,
        include_archived: bool = False,
    ) -> ArtifactReviewMarkerProjector | None:
        result = await session.execute(
            text(
                "SELECT updated_at FROM artifacts WHERE name = :artifact_type "
                "AND (archived_at IS NULL OR :include_archived) FOR SHARE"
            ),
            {"artifact_type": projection.artifact_type, "include_archived": include_archived},
        )
        catalog_updated_at = result.scalar_one_or_none()
        if catalog_updated_at != projection.catalog_updated_at:
            raise ArtifactCatalogChangedError(
                f"Artifact type {projection.artifact_type!r} changed during artifact persistence"
            )
        return projection.projector

    async def _lock_artifact_for_review_projection(
        self,
        session: AsyncSession,
        artifact_id: str,
        projection: ArtifactPersistenceProjection,
    ) -> tuple[ArtifactInstance | None, ArtifactReviewMarkerProjector | None]:
        # Archival gates creation only: existing instances keep their interaction state (including viewed) and
        # their updates keep the same locked catalog-version check.
        projector = await self._lock_artifact_review_marker_projection(session, projection, include_archived=True)
        result = await session.execute(
            select(ArtifactInstance).where(ArtifactInstance.id == artifact_id).with_for_update()
        )
        artifact = result.scalar_one_or_none()
        if artifact is not None and typing_cast(str, artifact.artifact_type) != projection.artifact_type:
            raise ValueError(
                f"Artifact {artifact_id!r} has type {artifact.artifact_type!r}, not {projection.artifact_type!r}"
            )
        return artifact, projector

    async def _project_artifact_review_marker(
        self,
        session: AsyncSession,
        artifact: ArtifactData,
        projector: ArtifactReviewMarkerProjector | None,
    ) -> bool:
        if artifact.draft is not None or projector is None:
            # A draft is invisible to the user until published; publication projects its marker.
            return False
        result = await session.execute(
            select(ConversationMarker)
            .where(
                ConversationMarker.conversation_id == artifact.conversation_id,
                ConversationMarker.kind == "needs_review",
                ConversationMarker.source_type == "artifact",
                ConversationMarker.source_id == artifact.id,
            )
            .with_for_update()
        )
        db_marker = result.scalar_one_or_none()
        existing = row_mapping.conversation_marker_to_data(db_marker) if db_marker is not None else None
        marker = projector(artifact, existing)
        if marker is None or marker == existing:
            return False
        self.validate_projected_review_marker(artifact, marker, db_marker)
        await session.merge(ConversationMarker(**marker.model_dump()))
        return True

    @staticmethod
    def validate_projected_review_marker(
        artifact: ArtifactData, marker: ConversationMarkerData, db_marker: ConversationMarker | None
    ) -> None:
        if (
            marker.conversation_id != artifact.conversation_id
            or marker.kind != "needs_review"
            or marker.source_type != "artifact"
            or marker.source_id != artifact.id
        ):
            raise ValueError(f"Invalid review marker projection for artifact {artifact.id}")
        if db_marker is not None and typing_cast(str, db_marker.id) != marker.id:
            raise ValueError(f"Review marker id changed for artifact {artifact.id}")

    @staticmethod
    async def _project_terminal_approval_marker(
        session: AsyncSession,
        artifact: ArtifactData,
        projection: ArtifactPersistenceProjection,
    ) -> bool:
        if not isinstance(projection, ApprovalArtifactPersistenceProjection):
            return False
        status = artifact.state["status"]
        if type(status) is not str:
            raise TypeError(f"Approval artifact {artifact.id} status must be a string")
        status = ApprovalStatus(status)
        if status == ApprovalStatus.PENDING:
            return False
        reason = artifact.state["reason"]
        if reason is not None and type(reason) is not str:
            raise TypeError(f"Approval artifact {artifact.id} reason must be a string or null")

        result = await session.execute(
            select(ConversationMarker)
            .where(
                ConversationMarker.conversation_id == artifact.conversation_id,
                ConversationMarker.kind == "needs_approval",
                ConversationMarker.state == "active",
                ConversationMarker.source_type == "approval_request",
                ConversationMarker.source_id == artifact.id,
            )
            .with_for_update()
        )
        marker = typing_cast(Any, result.scalar_one_or_none())
        if marker is None:
            return False

        marker_value = marker.value
        if type(marker_value) is not dict:
            raise TypeError(f"Approval marker {marker.id} value must be an exact object")
        if "background" in marker_value:
            if marker_value["background"] is not True:
                raise ValueError(f"Approval marker {marker.id} has an invalid background contract")
            if "run_id" in marker_value:
                raise ValueError(f"Background approval marker {marker.id} must not include run_id")
            run_id = None
        else:
            if "run_id" not in marker_value:
                raise ValueError(f"Approval marker {marker.id} is missing its exact run_id contract")
            run_id = marker_value["run_id"]
            if run_id is not None and (type(run_id) is not str or not run_id or run_id != run_id.strip()):
                raise ValueError(f"Approval marker {marker.id} has an invalid run_id")

        now = func.timezone("UTC", func.clock_timestamp())
        marker.state = "resolved"
        marker.resolved_at = now
        marker.updated_at = now

        if run_id is not None and status == ApprovalStatus.ORPHANED:
            run_result = await session.execute(
                select(ConversationRun)
                .where(
                    ConversationRun.id == run_id,
                    ConversationRun.conversation_id == artifact.conversation_id,
                )
                .with_for_update()
            )
            run = typing_cast(Any, run_result.scalar_one_or_none())
            if run is not None and run.status == "waiting_for_user":
                run.status = "failed"
                run.completed_at = now
                run.updated_at = now
                run.error_info = {
                    "error_type": "APPROVAL_ORPHANED",
                    "approval_request_id": artifact.id,
                    "message": reason,
                }
        return True

    async def create_artifact(
        self,
        artifact: ArtifactData,
        *,
        review_marker_projection: ArtifactPersistenceProjection,
    ) -> ArtifactData:
        """Create an artifact and its review markers in one transaction."""
        return await self.create_artifact_with_system_events(
            artifact,
            (),
            review_marker_projection=review_marker_projection,
        )

    @staticmethod
    def _published_artifact_system_events(
        artifact: ArtifactData,
        system_events: Sequence[dict[str, Any]],
    ) -> Sequence[dict[str, Any]]:
        """Replay context describes only published artifacts; publication writes a draft's summary."""
        return () if artifact.draft is not None else system_events

    @staticmethod
    async def _fence_artifact_draft_writer(session: AsyncSession, conversation_id: str) -> None:
        """Hold the writer's authority (bound root-turn lease or background job claim) for this transaction."""

        require_non_replay_writer()
        await lock_current_processing_claim_in_session(session)
        await fence_current_root_turn(session, conversation_id)

    async def create_artifact_with_system_events(
        self,
        artifact: ArtifactData,
        system_events: Sequence[JsonObject],
        *,
        review_marker_projection: ArtifactPersistenceProjection,
        session: AsyncSession | None = None,
    ) -> ArtifactData:
        """Create an artifact and its deterministic replay context in one transaction."""
        if artifact.artifact_type != review_marker_projection.artifact_type:
            raise ValueError("Artifact type does not match its review marker projection")
        try:
            async with write_scope(self.db, session) as scoped:
                review_marker_projector = await self._lock_artifact_review_marker_projection(
                    scoped,
                    review_marker_projection,
                )
                draft = artifact.draft
                if draft is not None:
                    if system_events:
                        raise ValueError("A draft artifact has no replay context until it is published")
                    if draft.of_artifact_id is not None:
                        raise ValueError("Draft revisions are forked from their published artifact")
                    await self._fence_artifact_draft_writer(scoped, artifact.conversation_id)
                db_artifact = ArtifactInstance(
                    id=artifact.id,
                    conversation_id=artifact.conversation_id,
                    artifact_type=artifact.artifact_type,
                    content=artifact.content,
                    state=artifact.state,
                    created_by_part_id=artifact.created_by_part_id,
                    updated_by_part_id=artifact.updated_by_part_id,
                    draft_owner_call_id=draft.owner_call_id if draft is not None else None,
                    draft_publisher_call_id=draft.publisher_call_id if draft is not None else None,
                )
                scoped.add(db_artifact)
                await conversation_part_queries.upsert_system_events_or_bump_conversation_activity(
                    scoped,
                    conversation_id=artifact.conversation_id,
                    system_events=system_events,
                )
                await scoped.flush()
                created = row_mapping.artifact_to_data(db_artifact)
                marker_changed = await self._project_artifact_review_marker(
                    scoped,
                    created,
                    review_marker_projector,
                )
            if marker_changed and session is None:
                await notify_conversation_stream_changed(artifact.conversation_id)
            return created

        except SQLAlchemyError as e:
            e.add_note(f"Failed to create artifact and system events {artifact.id}")
            raise

    def _artifact_list_filters(
        self,
        *,
        user_id: str,
        artifact_type: str | None,
        state: str | None,
        exclude_artifact_types: Sequence[str],
        scope_partition_key: str | None = None,
    ) -> list[Any]:
        filters: list[Any] = [
            Conversation.live(),
            ArtifactInstance.conversation_id == Conversation.id,
            ArtifactInstance.draft_owner_call_id.is_(None),
            ConversationGrantStore.conversation_grant_exists(user_id=user_id, required_access_level="viewer"),
        ]
        if scope_partition_key is not None:
            filters.append(Conversation.scope_partition_key == scope_partition_key)
        if artifact_type is not None:
            filters.append(ArtifactInstance.artifact_type == artifact_type)
        if state is not None:
            filters.append(ArtifactInstance.state.op("->>")("status") == state)
        if exclude_artifact_types:
            filters.append(~ArtifactInstance.artifact_type.in_(tuple(exclude_artifact_types)))
        return filters

    async def list_artifacts_for_user(
        self,
        user_id: str,
        *,
        artifact_type: str | None = None,
        state: str | None = None,
        exclude_artifact_types: Sequence[str] = (),
        limit: int = 50,
        after: tuple[datetime, str] | None = None,
        scope_partition_key: str | None = None,
        legacy_offset: int = 0,
        session: AsyncSession | None = None,
    ) -> list[ArtifactData]:
        """Artifacts in conversations visible to a user, newest first, after the ``(created_at, id)`` position."""
        try:
            async with session_scope(self.db, session) as scoped:
                stmt = (
                    select(ArtifactInstance)
                    .join(Conversation, ArtifactInstance.conversation_id == Conversation.id)
                    .where(
                        *self._artifact_list_filters(
                            user_id=user_id,
                            artifact_type=artifact_type,
                            state=state,
                            exclude_artifact_types=exclude_artifact_types,
                            scope_partition_key=scope_partition_key,
                        )
                    )
                    .order_by(desc(ArtifactInstance.created_at), desc(ArtifactInstance.id))
                    .limit(limit)
                )
                if after is not None:
                    stmt = stmt.where(tuple_(ArtifactInstance.created_at, ArtifactInstance.id) < after)
                result = await scoped.execute(with_legacy_offset(stmt, legacy_offset))
                return [row_mapping.artifact_to_data(artifact) for artifact in result.scalars().all()]
        except SQLAlchemyError as e:
            e.add_note(f"Failed to list artifacts for user {user_id}")
            raise

    async def count_artifacts_for_user(
        self,
        user_id: str,
        *,
        artifact_type: str | None = None,
        state: str | None = None,
        exclude_artifact_types: Sequence[str] = (),
        scope_partition_key: str | None = None,
        session: AsyncSession | None = None,
    ) -> int:
        """Count artifacts matching ``list_artifacts_for_user`` filters."""
        try:
            async with session_scope(self.db, session) as scoped:
                stmt = (
                    select(func.count())
                    .select_from(ArtifactInstance)
                    .join(Conversation, ArtifactInstance.conversation_id == Conversation.id)
                    .where(
                        *self._artifact_list_filters(
                            user_id=user_id,
                            artifact_type=artifact_type,
                            state=state,
                            exclude_artifact_types=exclude_artifact_types,
                            scope_partition_key=scope_partition_key,
                        )
                    )
                )
                return int((await scoped.scalar(stmt)) or 0)
        except SQLAlchemyError as e:
            e.add_note(f"Failed to count artifacts for user {user_id}")
            raise

    async def delete_artifact(self, artifact_id: str, *, session: AsyncSession | None = None) -> bool:
        """Delete an artifact and its review marker in one transaction."""
        try:
            async with write_scope(self.db, session) as scoped:
                result = await scoped.execute(
                    select(ArtifactInstance).where(ArtifactInstance.id == artifact_id).with_for_update()
                )
                artifact = result.scalar_one_or_none()
                if artifact is None:
                    return False
                conversation_id = typing_cast(str, artifact.conversation_id)
                await scoped.execute(
                    delete(ConversationMarker).where(
                        ConversationMarker.conversation_id == artifact.conversation_id,
                        ConversationMarker.kind == "needs_review",
                        ConversationMarker.source_type == "artifact",
                        ConversationMarker.source_id == artifact_id,
                    )
                )
                await scoped.delete(artifact)
            if session is None:
                await notify_conversation_stream_changed(conversation_id)
            return True
        except SQLAlchemyError as e:
            e.add_note(f"Failed to delete artifact {artifact_id}")
            raise

    async def update_artifact_state(
        self,
        artifact_id: str,
        state: JsonObject,
        *,
        review_marker_projection: ArtifactPersistenceProjection,
        session: AsyncSession | None = None,
    ) -> ArtifactData | None:
        """Update an artifact's state (user interaction state like sent, cancelled, etc.)."""
        try:
            artifact, _previous_state = await self._update_artifact_state_locked(
                artifact_id,
                state,
                review_marker_projection=review_marker_projection,
                session=session,
            )
            return artifact

        except SQLAlchemyError as e:
            e.add_note(f"Failed to update artifact state {artifact_id}")
            raise

    async def update_artifact_state_if_matches(
        self,
        artifact_id: str,
        state: JsonObject,
        expected_state: JsonObject,
        *,
        expected_content: JsonObject | None = None,
        required_approval_dispatch_job_id: str | None = None,
        review_marker_projection: ArtifactPersistenceProjection,
        session: AsyncSession | None = None,
    ) -> tuple[ArtifactData | None, JsonObject, bool]:
        """Update artifact state under lock only if expected current state values still match."""
        try:
            async with write_scope(self.db, session) as scoped:
                db_artifact, review_marker_projector = await self._lock_artifact_for_review_projection(
                    scoped,
                    artifact_id,
                    review_marker_projection,
                )
                if not db_artifact:
                    return None, {}, False

                current_content = db_artifact.content if isinstance(db_artifact.content, dict) else {}
                previous_state = dict(db_artifact.state) if isinstance(db_artifact.state, dict) else {}
                if required_approval_dispatch_job_id is not None:
                    if not isinstance(review_marker_projection, ApprovalArtifactPersistenceProjection):
                        raise ValueError("A required approval dispatch belongs only to an approval projection")
                    active_dispatch = await scoped.scalar(
                        select(ApprovalDispatchWait.protocol)
                        .join(BatchJob, ApprovalDispatchWait.job_id == BatchJob.id)
                        .where(
                            BatchJob.id == required_approval_dispatch_job_id,
                            BatchJob.status.in_(("queued", "processing")),
                            ApprovalDispatchWait.approval_id == artifact_id,
                            BatchJob.created_by_user_id == current_content["user_id"],
                            BatchJob.job_metadata["config"]["conversation_id"].astext == db_artifact.conversation_id,
                            BatchJob.job_metadata["config"]["tool_call_id"].astext == current_content["call_id"],
                            BatchJob.job_metadata["config"]["approval_wait_id"].astext == artifact_id,
                        )
                        .with_for_update(read=True, of=BatchJob)
                    )
                    if active_dispatch is None:
                        return row_mapping.artifact_to_data(db_artifact), previous_state, False
                    if active_dispatch == "foreground_v1":
                        live_run = await scoped.scalar(
                            foreground_dispatch_run_query(required_approval_dispatch_job_id).with_for_update(
                                read=True, of=(ConversationRun, ForegroundApprovalCheckpoint)
                            )
                        )
                        if live_run is None:
                            return row_mapping.artifact_to_data(db_artifact), previous_state, False
                matches = (expected_content is None or json_values_equal(current_content, expected_content)) and all(
                    json_values_equal(previous_state.get(key), value) for key, value in expected_state.items()
                )
                if not matches:
                    return row_mapping.artifact_to_data(db_artifact), previous_state, False

                next_state = self._merge_artifact_state(
                    db_artifact.artifact_type,
                    previous_state,
                    state,
                )
                if json_values_equal(next_state, previous_state):
                    return row_mapping.artifact_to_data(db_artifact), previous_state, True

                db_artifact.state = next_state
                flag_modified(db_artifact, "state")
                db_artifact.updated_at = utc_now_aware()
                await conversation_part_queries.bump_conversation_activity_for_artifact(
                    scoped, db_artifact.conversation_id
                )
                updated_artifact = row_mapping.artifact_to_data(db_artifact)
                marker_changed = await self._project_artifact_review_marker(
                    scoped,
                    updated_artifact,
                    review_marker_projector,
                )
                approval_marker_changed = await self._project_terminal_approval_marker(
                    scoped,
                    updated_artifact,
                    review_marker_projection,
                )
            if session is None and (
                marker_changed
                or approval_marker_changed
                or isinstance(review_marker_projection, ApprovalArtifactPersistenceProjection)
            ):
                await notify_conversation_stream_changed(updated_artifact.conversation_id)
            return updated_artifact, previous_state, True

        except SQLAlchemyError as e:
            e.add_note(f"Failed to conditionally update artifact state {artifact_id}")
            raise

    async def _update_artifact_state_locked(
        self,
        artifact_id: str,
        state: dict[str, Any],
        *,
        review_marker_projection: ArtifactPersistenceProjection,
        session: AsyncSession | None = None,
    ) -> tuple[ArtifactData | None, dict[str, Any]]:
        async with write_scope(self.db, session) as scoped:
            db_artifact, review_marker_projector = await self._lock_artifact_for_review_projection(
                scoped,
                artifact_id,
                review_marker_projection,
            )
            if not db_artifact:
                return None, {}

            previous_state = dict(db_artifact.state) if isinstance(db_artifact.state, dict) else {}

            # Lock and merge in one transaction so concurrent PATCHes serialize.
            next_state = self._merge_artifact_state(
                db_artifact.artifact_type,
                previous_state,
                state,
            )
            if json_values_equal(next_state, previous_state):
                return row_mapping.artifact_to_data(db_artifact), previous_state

            db_artifact.state = next_state
            flag_modified(db_artifact, "state")
            db_artifact.updated_at = utc_now_aware()  # ArtifactInstance.updated_at is TIMESTAMPTZ
            await conversation_part_queries.bump_conversation_activity_for_artifact(scoped, db_artifact.conversation_id)
            updated_artifact = row_mapping.artifact_to_data(db_artifact)
            marker_changed = await self._project_artifact_review_marker(
                scoped,
                updated_artifact,
                review_marker_projector,
            )
        if marker_changed and session is None:
            await notify_conversation_stream_changed(updated_artifact.conversation_id)
        return updated_artifact, previous_state

    async def update_artifact_state_and_system_events(
        self,
        artifact_id: str,
        state: JsonObject,
        system_events: Sequence[JsonObject] = (),
        *,
        system_event_builder: Callable[
            [ArtifactData, JsonObject],
            Awaitable[Sequence[JsonObject]] | Sequence[JsonObject],
        ]
        | None = None,
        review_marker_projection: ArtifactReviewMarkerProjection,
        session: AsyncSession | None = None,
    ) -> tuple[ArtifactData | None, JsonObject]:
        """Update artifact state and upsert deterministic system-event parts atomically."""
        try:
            async with write_scope(self.db, session) as scoped:
                db_artifact, review_marker_projector = await self._lock_artifact_for_review_projection(
                    scoped,
                    artifact_id,
                    review_marker_projection,
                )
                if not db_artifact:
                    return None, {}

                previous_state = dict(db_artifact.state) if isinstance(db_artifact.state, dict) else {}
                next_state = self._merge_artifact_state(
                    db_artifact.artifact_type,
                    previous_state,
                    state,
                )
                state_changed = not json_values_equal(next_state, previous_state)
                if state_changed:
                    db_artifact.state = next_state
                    flag_modified(db_artifact, "state")
                    db_artifact.updated_at = utc_now_aware()
                updated_artifact = row_mapping.artifact_to_data(db_artifact)
                resolved_system_events = await conversation_part_queries.build_system_events(
                    system_event_builder,
                    updated_artifact,
                    previous_state,
                )
                resolved_system_events = self._published_artifact_system_events(
                    updated_artifact, [*resolved_system_events, *system_events]
                )
                conversation_changed = bool(state_changed or resolved_system_events)

                if state_changed:
                    await conversation_part_queries.upsert_system_events_or_bump_conversation_activity(
                        scoped,
                        conversation_id=updated_artifact.conversation_id,
                        system_events=resolved_system_events,
                    )
                elif resolved_system_events:
                    await conversation_part_queries.upsert_system_event_parts(
                        scoped,
                        conversation_id=updated_artifact.conversation_id,
                        system_events=resolved_system_events,
                    )
                marker_changed = await self._project_artifact_review_marker(
                    scoped,
                    updated_artifact,
                    review_marker_projector,
                )
            if (conversation_changed or marker_changed) and session is None:
                await notify_conversation_stream_changed(updated_artifact.conversation_id)
            return updated_artifact, previous_state

        except SQLAlchemyError as e:
            e.add_note(f"Failed to update artifact state and system events {artifact_id}")
            raise

    async def update_artifact_state_and_system_events_if_matches(
        self,
        artifact_id: str,
        state: JsonObject,
        expected_state: JsonObject,
        system_events: Sequence[JsonObject] = (),
        *,
        expected_content: JsonObject | None = None,
        system_event_builder: Callable[
            [ArtifactData, JsonObject],
            Awaitable[Sequence[JsonObject]] | Sequence[JsonObject],
        ]
        | None = None,
        review_marker_projection: ArtifactReviewMarkerProjection,
        session: AsyncSession | None = None,
    ) -> tuple[ArtifactData | None, JsonObject, bool]:
        """Update artifact state and upsert deterministic system-event parts atomically if state matches."""
        try:
            async with write_scope(self.db, session) as scoped:
                db_artifact, review_marker_projector = await self._lock_artifact_for_review_projection(
                    scoped,
                    artifact_id,
                    review_marker_projection,
                )
                if not db_artifact:
                    return None, {}, False

                current_content = db_artifact.content if isinstance(db_artifact.content, dict) else {}
                previous_state = dict(db_artifact.state) if isinstance(db_artifact.state, dict) else {}
                matches = (expected_content is None or json_values_equal(current_content, expected_content)) and all(
                    json_values_equal(previous_state.get(key), value) for key, value in expected_state.items()
                )
                if not matches:
                    return row_mapping.artifact_to_data(db_artifact), previous_state, False

                next_state = self._merge_artifact_state(
                    db_artifact.artifact_type,
                    previous_state,
                    state,
                )
                state_changed = not json_values_equal(next_state, previous_state)
                if state_changed:
                    db_artifact.state = next_state
                    flag_modified(db_artifact, "state")
                    db_artifact.updated_at = utc_now_aware()
                updated_artifact = row_mapping.artifact_to_data(db_artifact)
                resolved_system_events = await conversation_part_queries.build_system_events(
                    system_event_builder,
                    updated_artifact,
                    previous_state,
                )
                resolved_system_events = self._published_artifact_system_events(
                    updated_artifact, [*resolved_system_events, *system_events]
                )
                conversation_changed = bool(state_changed or resolved_system_events)

                if state_changed:
                    await conversation_part_queries.upsert_system_events_or_bump_conversation_activity(
                        scoped,
                        conversation_id=updated_artifact.conversation_id,
                        system_events=resolved_system_events,
                    )
                elif resolved_system_events:
                    await conversation_part_queries.upsert_system_event_parts(
                        scoped,
                        conversation_id=updated_artifact.conversation_id,
                        system_events=resolved_system_events,
                    )
                marker_changed = await self._project_artifact_review_marker(
                    scoped,
                    updated_artifact,
                    review_marker_projector,
                )
            if (conversation_changed or marker_changed) and session is None:
                await notify_conversation_stream_changed(updated_artifact.conversation_id)
            return updated_artifact, previous_state, True

        except SQLAlchemyError as e:
            e.add_note(f"Failed to conditionally update artifact state and system events {artifact_id}")
            raise

    @staticmethod
    def _merge_artifact_state(
        artifact_type: str,
        previous_state: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        return normalize_artifact_state(artifact_type, {**previous_state, **state})

    async def update_artifact_content(
        self,
        artifact_id: str,
        content: JsonObject,
        updated_by_part_id: str,
        expected_version: int | None = None,
        merge_content: bool = False,
        merge_content_base: JsonObject | None = None,
        bump_conversation_activity: bool = True,
        *,
        review_marker_projection: ArtifactPersistenceProjection,
        session: AsyncSession | None = None,
    ) -> ArtifactData | None:
        """Update an artifact's content (agent updating an existing artifact)."""
        try:
            async with write_scope(self.db, session) as scoped:
                db_artifact, review_marker_projector = await self._lock_artifact_for_review_projection(
                    scoped,
                    artifact_id,
                    review_marker_projection,
                )
                if not db_artifact:
                    return None

                conversation_part_queries.raise_if_artifact_version_mismatch(db_artifact, artifact_id, expected_version)

                current_content = db_artifact.content if isinstance(db_artifact.content, dict) else {}
                if merge_content:
                    missing = object()
                    merged_content = dict(current_content)
                    for key, value in content.items():
                        if merge_content_base is None or current_content.get(key, missing) == merge_content_base.get(
                            key, missing
                        ):
                            merged_content[key] = value
                    content = merged_content
                if json_values_equal(content, current_content):
                    return row_mapping.artifact_to_data(db_artifact)

                db_artifact.content = content
                flag_modified(db_artifact, "content")
                db_artifact.updated_by_part_id = updated_by_part_id
                db_artifact.updated_at = utc_now_aware()  # ArtifactInstance.updated_at is TIMESTAMPTZ
                if bump_conversation_activity:
                    await conversation_part_queries.bump_conversation_activity_for_artifact(
                        scoped, db_artifact.conversation_id
                    )
                updated_artifact = row_mapping.artifact_to_data(db_artifact)
                marker_changed = await self._project_artifact_review_marker(
                    scoped,
                    updated_artifact,
                    review_marker_projector,
                )
            if marker_changed and session is None:
                await notify_conversation_stream_changed(updated_artifact.conversation_id)
            return updated_artifact

        except SQLAlchemyError as e:
            e.add_note(f"Failed to update artifact content {artifact_id}")
            raise

    async def update_artifact_content_with_system_events(
        self,
        artifact_id: str,
        content: JsonObject,
        updated_by_part_id: str,
        system_events: Sequence[JsonObject] = (),
        expected_version: int | None = None,
        preserve_content_keys: Sequence[str] = (),
        *,
        expected_updated_at: str | None = None,
        system_event_builder: Callable[
            [ArtifactData, JsonObject],
            Awaitable[Sequence[JsonObject]] | Sequence[JsonObject],
        ]
        | None = None,
        review_marker_projection: ArtifactReviewMarkerProjection,
        session: AsyncSession | None = None,
    ) -> ArtifactData | None:
        """Update artifact content and upsert deterministic system-event parts atomically."""
        try:
            async with write_scope(self.db, session) as scoped:
                db_artifact, review_marker_projector = await self._lock_artifact_for_review_projection(
                    scoped,
                    artifact_id,
                    review_marker_projection,
                )
                if not db_artifact:
                    return None

                conversation_part_queries.raise_if_artifact_version_mismatch(db_artifact, artifact_id, expected_version)
                if expected_updated_at is not None and db_artifact.updated_at.isoformat() != expected_updated_at:
                    raise OptimisticLockError("This artifact changed. Refresh it before editing.")

                current_content = db_artifact.content if isinstance(db_artifact.content, dict) else {}
                if preserve_content_keys:
                    preserved_content = {
                        key: current_content[key] for key in preserve_content_keys if key in current_content
                    }
                    content = {**content, **preserved_content}
                content_changed = not json_values_equal(content, current_content)
                if content_changed:
                    db_artifact.content = content
                    flag_modified(db_artifact, "content")
                    db_artifact.updated_by_part_id = updated_by_part_id
                    db_artifact.updated_at = utc_now_aware()
                updated_artifact = row_mapping.artifact_to_data(db_artifact)
                resolved_system_events = await conversation_part_queries.build_system_events(
                    system_event_builder,
                    updated_artifact,
                    current_content,
                )
                resolved_system_events = self._published_artifact_system_events(
                    updated_artifact, [*resolved_system_events, *system_events]
                )

                if content_changed:
                    await conversation_part_queries.upsert_system_events_or_bump_conversation_activity(
                        scoped,
                        conversation_id=updated_artifact.conversation_id,
                        system_events=resolved_system_events,
                    )
                elif resolved_system_events:
                    await conversation_part_queries.upsert_system_event_parts(
                        scoped,
                        conversation_id=updated_artifact.conversation_id,
                        system_events=resolved_system_events,
                    )
                marker_changed = await self._project_artifact_review_marker(
                    scoped,
                    updated_artifact,
                    review_marker_projector,
                )
            if marker_changed and session is None:
                await notify_conversation_stream_changed(updated_artifact.conversation_id)
            return updated_artifact

        except SQLAlchemyError as e:
            e.add_note(f"Failed to update artifact content and system events {artifact_id}")
            raise

    @staticmethod
    def _verify_selected_artifact_draft(current: ArtifactData | None, selected: ArtifactData) -> None:
        """Publication uses exactly the private draft selected before acquiring database locks."""
        if (
            current is None
            or selected.draft is None
            or current.id != selected.id
            or current.artifact_type != selected.artifact_type
            or current.conversation_id != selected.conversation_id
            or current.draft != selected.draft
            or not json_values_equal(current.content, selected.content)
            or not json_values_equal(current.state, selected.state)
        ):
            raise ArtifactContentConflict("The selected draft changed before it could be presented")

    async def update_artifact_content_state_with_system_events(
        self,
        artifact_id: str,
        content: JsonObject,
        state: JsonObject,
        updated_by_part_id: str,
        system_events: Sequence[JsonObject] = (),
        *,
        expected_content_hash: str | None = None,
        content_transformer: Callable[[ArtifactData], JsonObject] | None = None,
        system_event_builder: Callable[
            [ArtifactData],
            Awaitable[Sequence[JsonObject]] | Sequence[JsonObject],
        ]
        | None = None,
        review_marker_projection: ArtifactPersistenceProjection,
        published_draft_revision_id: str | None = None,
        selected_draft: ArtifactData | None = None,
        session: AsyncSession | None = None,
    ) -> ArtifactData | None:
        """Update artifact content/state and upsert deterministic system-event parts atomically.

        ``published_draft_revision_id`` names the child draft revision whose content this update publishes; the
        draft is rebased onto the result in the same transaction, guarded by ``expected_content_hash``.
        """
        if (published_draft_revision_id is None) != (selected_draft is None):
            raise ValueError("Draft publication requires exactly its selected draft snapshot")
        if selected_draft is not None and (
            selected_draft.id != published_draft_revision_id
            or selected_draft.draft is None
            or selected_draft.draft.of_artifact_id != artifact_id
            or selected_draft.draft.base_content_hash != expected_content_hash
            or not json_values_equal(content, selected_draft.content)
            or not json_values_equal(state, selected_draft.state)
        ):
            raise ValueError("Draft publication does not match its selected draft snapshot")
        if published_draft_revision_id is not None and expected_content_hash is None:
            raise ValueError("Publishing a draft revision requires the hash it was based on")
        try:
            async with write_scope(self.db, session) as scoped:
                if selected_draft is not None:
                    await self._fence_artifact_draft_writer(scoped, selected_draft.conversation_id)
                db_artifact, review_marker_projector = await self._lock_artifact_for_review_projection(
                    scoped,
                    artifact_id,
                    review_marker_projection,
                )
                if not db_artifact:
                    if selected_draft is not None:
                        raise ArtifactContentConflict("The published artifact no longer exists")
                    return None
                if selected_draft is not None:
                    if db_artifact.draft_owner_call_id is not None:
                        raise ValueError(f"Artifact {artifact_id!r} is a draft, not a published artifact")
                    revision = await scoped.scalar(
                        select(ArtifactInstance)
                        .where(ArtifactInstance.id == published_draft_revision_id)
                        .with_for_update()
                    )
                    self._verify_selected_artifact_draft(
                        row_mapping.artifact_to_data(revision) if revision is not None else None, selected_draft
                    )
                    if (
                        typing_cast(str, db_artifact.conversation_id) != selected_draft.conversation_id
                        or typing_cast(str, db_artifact.artifact_type) != selected_draft.artifact_type
                    ):
                        raise ArtifactContentConflict("The published artifact no longer matches the selected draft")

                previous_state = dict(db_artifact.state) if isinstance(db_artifact.state, dict) else {}
                current_content = db_artifact.content if isinstance(db_artifact.content, dict) else {}
                if expected_content_hash is not None and canonical_json_hash(current_content) != expected_content_hash:
                    raise ArtifactContentConflict("Artifact content changed. Read the current content before retrying.")
                if content_transformer is not None:
                    content = content_transformer(row_mapping.artifact_to_data(db_artifact))
                next_state = self._merge_artifact_state(db_artifact.artifact_type, previous_state, state)
                content_changed = not json_values_equal(content, current_content)
                state_changed = not json_values_equal(next_state, previous_state)
                if content_changed:
                    db_artifact.content = content
                    flag_modified(db_artifact, "content")
                    db_artifact.updated_by_part_id = updated_by_part_id
                if state_changed:
                    db_artifact.state = next_state
                    flag_modified(db_artifact, "state")
                if content_changed or state_changed:
                    db_artifact.updated_at = utc_now_aware()
                updated_artifact = row_mapping.artifact_to_data(db_artifact)
                resolved_system_events = await conversation_part_queries.build_system_events(
                    system_event_builder, updated_artifact
                )
                resolved_system_events = self._published_artifact_system_events(
                    updated_artifact, [*resolved_system_events, *system_events]
                )
                conversation_changed = bool(content_changed or state_changed or resolved_system_events)

                if content_changed or state_changed:
                    await conversation_part_queries.upsert_system_events_or_bump_conversation_activity(
                        scoped,
                        conversation_id=updated_artifact.conversation_id,
                        system_events=resolved_system_events,
                    )
                elif resolved_system_events:
                    await conversation_part_queries.upsert_system_event_parts(
                        scoped,
                        conversation_id=updated_artifact.conversation_id,
                        system_events=resolved_system_events,
                    )
                marker_changed = await self._project_artifact_review_marker(
                    scoped,
                    updated_artifact,
                    review_marker_projector,
                )
                if published_draft_revision_id is not None:
                    rebased = await scoped.execute(
                        text(
                            "UPDATE artifact_instances SET draft_base_content_hash = :published_hash "
                            "WHERE id = :draft_id AND draft_of_artifact_id = :artifact_id "
                            "AND draft_base_content_hash = :base_hash"
                        ),
                        {
                            "published_hash": canonical_json_hash(updated_artifact.content),
                            "draft_id": published_draft_revision_id,
                            "artifact_id": artifact_id,
                            "base_hash": expected_content_hash,
                        },
                    )
                    if typing_cast(CursorResult[Any], rebased).rowcount != 1:  # stubs type DML execute() as Result
                        raise ArtifactContentConflict(
                            f"Draft revision {published_draft_revision_id!r} was published concurrently"
                        )
            if (conversation_changed or marker_changed) and session is None:
                await notify_conversation_stream_changed(updated_artifact.conversation_id)
            return updated_artifact

        except SQLAlchemyError as e:
            e.add_note(f"Failed to update artifact content/state and system events {artifact_id}")
            raise

    async def fork_artifact_draft_revision(
        self,
        artifact_id: str,
        *,
        draft_id: str,
        conversation_id: str,
        owner_call_id: str,
        publisher_call_id: str | None,
        session: AsyncSession | None = None,
    ) -> ArtifactData:
        """Return the execution's draft revision of a published artifact, copying it on first write."""
        async with write_scope(self.db, session) as session:
            await self._fence_artifact_draft_writer(session, conversation_id)
            published = await session.scalar(
                select(ArtifactInstance).where(ArtifactInstance.id == artifact_id).with_for_update()
            )
            if published is None:
                raise ValueError(f"Artifact {artifact_id!r} does not exist")
            if published.draft_owner_call_id is not None:
                raise ValueError(f"Artifact {artifact_id!r} is a draft, not a published artifact")
            if typing_cast(str, published.conversation_id) != conversation_id:
                raise ArtifactContentConflict("Artifact moved out of the authoring conversation")
            await session.execute(
                pg_insert(ArtifactInstance)
                .values(
                    id=draft_id,
                    conversation_id=conversation_id,
                    artifact_type=published.artifact_type,
                    content=published.content,
                    state=published.state,
                    created_by_part_id=published.created_by_part_id,
                    updated_by_part_id=published.updated_by_part_id,
                    draft_owner_call_id=owner_call_id,
                    draft_publisher_call_id=publisher_call_id,
                    draft_of_artifact_id=artifact_id,
                    draft_base_content_hash=canonical_json_hash(published.content),
                )
                .on_conflict_do_nothing(
                    index_elements=["draft_of_artifact_id", "draft_owner_call_id"],
                    index_where=text("draft_of_artifact_id IS NOT NULL"),
                )
            )
            revision = await session.scalar(
                select(ArtifactInstance).where(
                    ArtifactInstance.draft_of_artifact_id == artifact_id,
                    ArtifactInstance.draft_owner_call_id == owner_call_id,
                )
            )
            return row_mapping.artifact_to_data(typing_cast(ArtifactInstance, revision))

    async def publish_artifact_draft(
        self,
        artifact_id: str,
        *,
        owner_call_id: str,
        selected_draft: ArtifactData,
        system_event_builder: Callable[[ArtifactData], Awaitable[Sequence[JsonObject]]],
        review_marker_projection: ArtifactPersistenceProjection,
        session: AsyncSession | None = None,
    ) -> ArtifactData:
        """Make a root-presentable new-artifact draft visible, writing the replay context it withheld."""
        async with write_scope(self.db, session) as scoped:
            if selected_draft.id != artifact_id:
                raise ValueError("Selected draft id does not match the publication target")
            await self._fence_artifact_draft_writer(scoped, selected_draft.conversation_id)
            db_artifact, review_marker_projector = await self._lock_artifact_for_review_projection(
                scoped, artifact_id, review_marker_projection
            )
            if db_artifact is None:
                raise ArtifactContentConflict(f"Selected draft {artifact_id!r} no longer exists")
            self._verify_selected_artifact_draft(row_mapping.artifact_to_data(db_artifact), selected_draft)
            draft = row_mapping.artifact_to_data(db_artifact).draft
            if (
                draft is None
                or draft.owner_call_id != owner_call_id
                or draft.publisher_call_id is not None
                or draft.of_artifact_id is not None
            ):
                raise ArtifactContentConflict(f"Draft {artifact_id!r} changed hands before it could be published")
            conversation_id = typing_cast(str, db_artifact.conversation_id)
            db_artifact.draft_owner_call_id = None
            db_artifact.draft_publisher_call_id = None
            published = row_mapping.artifact_to_data(db_artifact)
            await conversation_part_queries.upsert_system_events_or_bump_conversation_activity(
                scoped,
                conversation_id=conversation_id,
                system_events=await system_event_builder(published),
            )
            await self._project_artifact_review_marker(scoped, published, review_marker_projector)
        if session is None:
            await notify_conversation_stream_changed(conversation_id)
        return published

    async def promote_artifact_draft(
        self,
        artifact_id: str,
        *,
        owner_call_id: str,
        selected_draft: ArtifactData,
        presenter_call_id: str,
        publisher_call_id: str | None,
        session: AsyncSession | None = None,
    ) -> ArtifactData:
        """Hand a child's draft to the nested manager that presented it; that manager's parent publishes next."""
        try:
            async with write_scope(self.db, session) as session:
                if selected_draft.id != artifact_id:
                    raise ValueError("Selected draft id does not match the publication target")
                await self._fence_artifact_draft_writer(session, selected_draft.conversation_id)
                db_artifact = await session.scalar(
                    select(ArtifactInstance).where(ArtifactInstance.id == artifact_id).with_for_update()
                )
                self._verify_selected_artifact_draft(
                    row_mapping.artifact_to_data(db_artifact) if db_artifact is not None else None, selected_draft
                )
                if (
                    db_artifact is None
                    or (draft := row_mapping.artifact_to_data(db_artifact).draft) is None
                    or draft.owner_call_id != owner_call_id
                    or draft.publisher_call_id != presenter_call_id
                ):
                    raise ArtifactContentConflict(f"Draft {artifact_id!r} changed hands before it could be presented")
                db_artifact.draft_owner_call_id = presenter_call_id
                db_artifact.draft_publisher_call_id = publisher_call_id
                await session.flush()
                return row_mapping.artifact_to_data(db_artifact)
        except IntegrityError as exc:
            raise ArtifactContentConflict(
                f"Draft {artifact_id!r} revises an artifact this agent already holds its own draft of"
            ) from exc

    async def upsert_artifact_action_and_project_review_marker(
        self,
        *,
        conversation_id: str,
        system_event: JsonObject,
        artifact_id: str,
        action_name: str,
        event_limit: int,
        review_marker_projection: ArtifactReviewMarkerProjection,
        expected_updated_at: str | None = None,
        outbox_intent: tuple[str, JsonObject] | None = None,
        session: AsyncSession | None = None,
    ) -> bool:
        """Persist an artifact action against the catalog policy loaded by its caller."""

        outbox_id: str | None = None
        async with write_scope(self.db, session) as scoped:
            db_artifact, review_marker_projector = await self._lock_artifact_for_review_projection(
                scoped,
                artifact_id,
                review_marker_projection,
            )
            if db_artifact is None:
                raise ValueError(f"Artifact {artifact_id!r} does not exist")
            if typing_cast(str, db_artifact.conversation_id) != conversation_id:
                raise ValueError(f"Artifact {artifact_id!r} does not belong to conversation {conversation_id!r}")
            if db_artifact.draft_owner_call_id is not None:
                raise ValueError(f"Artifact {artifact_id!r} is an unpublished draft and accepts no actions")
            part_id = system_event.get("part_id")
            if not isinstance(part_id, str) or not part_id:
                raise ValueError("Artifact action system event requires a non-empty part_id")
            prefix = f"ctx_action_{artifact_id}_{action_name}_"
            count_result = await scoped.execute(
                text(
                    """
                    SELECT
                        EXISTS (
                            SELECT 1
                            FROM conversation_parts
                            WHERE conversation_id = :conversation_id
                              AND id = :part_id
                        ) AS existing_event,
                        count(*) FILTER (WHERE strpos(id, :prefix) = 1) AS event_count
                    FROM conversation_parts
                    WHERE conversation_id = :conversation_id
                      AND part_type = 'system_event'
                      AND replaced_at IS NULL
                    """
                ),
                {
                    "conversation_id": conversation_id,
                    "part_id": part_id,
                    "prefix": prefix,
                },
            )
            count = count_result.one()
            if count.existing_event:
                return False
            if expected_updated_at is not None and db_artifact.updated_at.isoformat() != expected_updated_at:
                raise ArtifactContentConflict("This artifact changed. Reload it before submitting.")
            if int(count.event_count or 0) >= event_limit:
                raise ArtifactActionEventLimitError(
                    f"Artifact action {action_name!r} already has {event_limit} recorded events "
                    f"for artifact {artifact_id}."
                )
            await conversation_part_queries.upsert_system_event_parts(
                scoped,
                conversation_id=conversation_id,
                system_events=(system_event,),
            )
            if outbox_intent is not None:
                outbox_id = await outbox_service.enqueue_outbox_in_session(scoped, outbox_intent[0], outbox_intent[1])
            if action_name in review_marker_projection.review_resolves_on:
                artifact = row_mapping.artifact_to_data(db_artifact)
                artifact = artifact.model_copy(update={"state": {**artifact.state, action_name: True}})
                await self._project_artifact_review_marker(
                    scoped,
                    artifact,
                    review_marker_projector,
                )
        if session is not None:  # the caller's commit owns the outbox wake and the stream wake
            return True
        if outbox_id is not None and outbox_intent is not None:
            try:
                outbox_service.schedule_outbox_apply(outbox_id, outbox_intent[0], outbox_intent[1])
            except RuntimeError:
                logger.warning(
                    "Artifact action committed; the outbox worker will apply its follow-up",
                    event="artifact.action.inline_wake_failed",
                    data={"artifact_id": artifact_id, "outbox_id": outbox_id},
                    exc_info=True,
                )
        await notify_conversation_stream_changed(conversation_id)
        return True
