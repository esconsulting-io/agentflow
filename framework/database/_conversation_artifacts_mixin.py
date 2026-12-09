"""Published-artifact reads scoped to one conversation."""

from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from framework.database._mixin_contract import ConversationArtifactsHost
from framework.database.base import ArtifactData
from framework.database.migration_models import ArtifactInstance


class _ConversationArtifactsMixin(ConversationArtifactsHost):
    async def get_artifacts_by_conversation(
        self,
        conversation_id: str,
        *,
        exclude_artifact_types: Sequence[str] = (),
        limit: int | None = None,
    ) -> list[ArtifactData]:
        """A conversation's published artifacts in creation order; the first ``limit`` when given."""
        try:
            async with self.async_session_factory() as session:
                stmt = (
                    select(ArtifactInstance)
                    .where(
                        ArtifactInstance.conversation_id == conversation_id,
                        ArtifactInstance.draft_owner_call_id.is_(None),
                    )
                    .order_by(ArtifactInstance.created_at, ArtifactInstance.id)
                )
                if exclude_artifact_types:
                    stmt = stmt.where(ArtifactInstance.artifact_type.not_in(exclude_artifact_types))
                if limit is not None:
                    stmt = stmt.limit(limit)
                result = await session.execute(stmt)
                artifacts = result.scalars().all()

                return [self._artifact_to_data(a) for a in artifacts]

        except SQLAlchemyError as e:
            e.add_note(f"Failed to get artifacts for conversation {conversation_id}")
            raise

    async def get_artifacts_by_ids(
        self,
        conversation_id: str,
        artifact_ids: Sequence[str],
    ) -> list[ArtifactData]:
        """Get referenced artifacts scoped to a conversation."""
        try:
            async with self.async_session_factory() as session:
                stmt = select(ArtifactInstance).where(
                    ArtifactInstance.conversation_id == conversation_id,
                    ArtifactInstance.id.in_(artifact_ids),
                    ArtifactInstance.draft_owner_call_id.is_(None),
                )
                result = await session.execute(stmt)
                return [self._artifact_to_data(artifact) for artifact in result.scalars().all()]

        except SQLAlchemyError as e:
            e.add_note(f"Failed to get artifacts by ID for conversation {conversation_id}")
            raise
