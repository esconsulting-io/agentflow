"""Artifact reads: by id, by type, per conversation, and draft revisions/states."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.database import row_mapping
from agentflow_core.database.base import ArtifactData
from agentflow_core.database.migration_models import ArtifactInstance, ArtifactModel
from agentflow_core.utils.db_session import session_scope

if TYPE_CHECKING:
    from agentflow_core.database.postgresql import PostgreSQLSessionPool


@dataclass(frozen=True, slots=True)
class ArtifactReadStore:
    db: "PostgreSQLSessionPool"

    async def get_artifacts_by_conversation(
        self,
        conversation_id: str,
        *,
        exclude_artifact_types: Sequence[str] = (),
        limit: int | None = None,
        session: AsyncSession | None = None,
    ) -> list[ArtifactData]:
        """A conversation's published artifacts in creation order; the first ``limit`` when given."""
        try:
            async with session_scope(self.db, session) as scoped:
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
                result = await scoped.execute(stmt)
                artifacts = result.scalars().all()

                return [row_mapping.artifact_to_data(a) for a in artifacts]

        except SQLAlchemyError as e:
            e.add_note(f"Failed to get artifacts for conversation {conversation_id}")
            raise

    async def authored_titles(self, conversation_id: str, artifact_ids: set[str]) -> dict[tuple[str, str], str]:
        """Read only presentation labels for published custom cards referenced in this conversation."""
        if not artifact_ids:
            return {}
        stmt = (
            select(
                ArtifactInstance.id,
                ArtifactInstance.artifact_type,
                ArtifactInstance.content["title"],
                ArtifactModel.label,
            )
            .join(ArtifactModel, ArtifactModel.name == ArtifactInstance.artifact_type)
            .where(
                ArtifactInstance.conversation_id == conversation_id,
                ArtifactInstance.id.in_(artifact_ids),
                ArtifactInstance.draft_owner_call_id.is_(None),
                ArtifactModel.mdx_source.is_not(None),
            )
        )
        async with session_scope(self.db, None) as session:
            rows = await session.execute(stmt)
            return {
                (id_, kind): title if isinstance(title, str) and title.strip() else label
                for id_, kind, title, label in rows
            }

    async def get_artifacts_by_ids(
        self,
        conversation_id: str,
        artifact_ids: Sequence[str],
        *,
        session: AsyncSession | None = None,
    ) -> list[ArtifactData]:
        """Get referenced artifacts scoped to a conversation."""
        try:
            async with session_scope(self.db, session) as scoped:
                stmt = select(ArtifactInstance).where(
                    ArtifactInstance.conversation_id == conversation_id,
                    ArtifactInstance.id.in_(artifact_ids),
                    ArtifactInstance.draft_owner_call_id.is_(None),
                )
                result = await scoped.execute(stmt)
                return [row_mapping.artifact_to_data(artifact) for artifact in result.scalars().all()]

        except SQLAlchemyError as e:
            e.add_note(f"Failed to get artifacts by ID for conversation {conversation_id}")
            raise

    async def get_artifact(self, artifact_id: str, *, session: AsyncSession | None = None) -> ArtifactData | None:
        """Get an artifact by ID."""
        try:
            async with session_scope(self.db, session) as scoped:
                db_artifact = await scoped.get(ArtifactInstance, artifact_id)
                return row_mapping.artifact_to_data(db_artifact) if db_artifact else None

        except SQLAlchemyError as e:
            e.add_note(f"Failed to get artifact {artifact_id}")
            raise

    async def get_artifacts_by_type(
        self,
        artifact_type: str,
        conversation_id: str | None = None,
        *,
        session: AsyncSession | None = None,
    ) -> list[ArtifactData]:
        """Get artifacts filtered by type, optionally scoped to a conversation.

        Ordered by ``(created_at, id)`` ascending.
        """
        try:
            async with session_scope(self.db, session) as scoped:
                stmt = select(ArtifactInstance).where(
                    ArtifactInstance.artifact_type == artifact_type,
                    ArtifactInstance.draft_owner_call_id.is_(None),
                )
                if conversation_id is not None:
                    stmt = stmt.where(ArtifactInstance.conversation_id == conversation_id)
                stmt = stmt.order_by(ArtifactInstance.created_at, ArtifactInstance.id)
                result = await scoped.execute(stmt)
                artifacts = result.scalars().all()

                return [row_mapping.artifact_to_data(a) for a in artifacts]

        except SQLAlchemyError as e:
            e.add_note(f"Failed to get artifacts for type {artifact_type} conversation {conversation_id}")
            raise

    async def get_artifact_draft_revision(
        self, artifact_id: str, owner_call_id: str, *, session: AsyncSession | None = None
    ) -> ArtifactData | None:
        """The draft revision of a published artifact held by one delegated execution."""
        async with session_scope(self.db, session) as scoped:
            db_artifact = await scoped.scalar(
                select(ArtifactInstance).where(
                    ArtifactInstance.draft_of_artifact_id == artifact_id,
                    ArtifactInstance.draft_owner_call_id == owner_call_id,
                )
            )
            return row_mapping.artifact_to_data(db_artifact) if db_artifact is not None else None

    async def get_artifact_draft_states(
        self, artifact_ids: Sequence[str], *, session: AsyncSession | None = None
    ) -> dict[str, bool]:
        """For each existing artifact among ``artifact_ids``: whether it is an unpublished draft."""
        if not artifact_ids:
            return {}
        async with session_scope(self.db, session) as scoped:
            rows = await scoped.execute(
                select(ArtifactInstance.id, ArtifactInstance.draft_owner_call_id.is_not(None)).where(
                    ArtifactInstance.id.in_(list(artifact_ids))
                )
            )
            return {cast(str, artifact_id): bool(is_draft) for artifact_id, is_draft in rows.all()}
