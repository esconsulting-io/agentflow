"""Test transactions for catalog callers that do not own an endpoint session."""

from collections.abc import Callable
from typing import Any

from sqlalchemy.exc import SQLAlchemyError

from agentflow_core.catalog_authoring.content_catalog_store import ContentCatalogStore
from agentflow_core.database.base import ArtifactReviewMarkerProjection
from agentflow_core.database.conversation_stream_notifications import notify_conversation_streams_changed
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.utils.db_session import write_scope
from agentflow_core.utils.json_types import JsonObject

logger = get_logger()


class CatalogWrites(ContentCatalogStore):
    async def update_db_artifact(
        self,
        artifact_id: str,
        artifact_type: str,
        review_marker_projection_factory: Callable[[JsonObject], ArtifactReviewMarkerProjection] | None,
        **artifact_updates: Any,
    ) -> JsonObject | None:
        """Update an artifact type and its affected markers atomically.

        Callers must explicitly pass the marker factory when review metadata
        changes. The factory receives the locked, updated catalog row.
        """
        changed_conversations: set[str] = set()
        try:
            async with write_scope(self.db, None) as owned:
                row, changed_conversations = await self.update_artifact_type_in_session(
                    owned, artifact_id, artifact_type, review_marker_projection_factory, **artifact_updates
                )
                if row is None:
                    return None
        except SQLAlchemyError as e:
            e.add_note(f"Failed to update artifact {artifact_id!r} with review projection")
            raise

        await notify_conversation_streams_changed(changed_conversations)
        return row

    async def archive_db_artifact(
        self,
        artifact_id: str,
        artifact_type: str,
    ) -> bool:
        """Archive a type and resolve its active review markers atomically."""
        try:
            async with write_scope(self.db, None) as owned:
                archived, conversation_ids = await self.archive_artifact_type_in_session(
                    owned, artifact_id, artifact_type
                )
        except SQLAlchemyError as e:
            e.add_note(f"Failed to archive artifact {artifact_id!r}")
            raise

        if archived:
            logger.info(
                f"Archived artifact {artifact_id!r}",
                event="artifact_archived",
                data={"artifact_id": artifact_id},
            )
        await notify_conversation_streams_changed(conversation_ids)
        return archived
