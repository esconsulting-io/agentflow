"""Artifact reads: by id, by type, per conversation, and draft revisions/states."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, NotRequired, TypedDict, cast

from sqlalchemy import case, func, literal, select
from sqlalchemy.dialects.postgresql import JSONB, JSONPATH
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.database import row_mapping
from agentflow_core.database.base import ArtifactData
from agentflow_core.database.migration_models import ArtifactInstance, ArtifactModel
from agentflow_core.utils.db_session import session_scope

if TYPE_CHECKING:
    from agentflow_core.database.postgresql import PostgreSQLSessionPool


class SlatMetadata(TypedDict):
    title: str
    status_label: NotRequired[str]
    display_config: NotRequired[dict[str, Any]]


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

    async def slat_metadata(self, conversation_id: str, artifact_ids: set[str]) -> dict[tuple[str, str], SlatMetadata]:
        """Batch published slat titles and public status fields without returning the instance state."""
        if not artifact_ids:
            return {}
        stmt = (
            select(
                ArtifactInstance.id,
                ArtifactInstance.artifact_type,
                ArtifactInstance.content["title"],
                ArtifactModel.label,
                ArtifactModel.actions,
                ArtifactInstance.state["status_label"],
                ArtifactInstance.state["stream_status"],
                case(
                    (
                        ArtifactInstance.artifact_type == "draft_plan",
                        func.jsonb_path_query_array(
                            ArtifactInstance.content, func.cast(literal("$.steps[*].status"), JSONPATH), type_=JSONB
                        ),
                    ),
                ),
                func.jsonb_path_query_array(
                    ArtifactInstance.state,
                    func.cast(literal("$.keyvalue() ? (@.value == true).key"), JSONPATH),
                    type_=JSONB,
                ),
            )
            .join(ArtifactModel, ArtifactModel.name == ArtifactInstance.artifact_type)
            .where(
                ArtifactInstance.conversation_id == conversation_id,
                ArtifactInstance.id.in_(artifact_ids),
                ArtifactInstance.draft_owner_call_id.is_(None),
            )
        )
        async with session_scope(self.db, None) as session:
            rows = await session.execute(stmt)
            metadata = {}
            for id_, kind, title, label, actions, status, stream_status, steps, flags in rows:
                ref: SlatMetadata = {"title": title if isinstance(title, str) and title.strip() else label}
                if isinstance(status, str) and status.strip():
                    ref["status_label"] = status
                completed = {key: True for key in flags if key in actions}
                display: dict[str, Any] = {}
                if completed:
                    display["action_state"] = completed
                if stream_status in ("cancelled", "error", "in_progress", "executing"):
                    display["stream_status"] = stream_status
                if kind == "draft_plan" and steps:
                    display["plan_progress"] = {"completed": steps.count("completed"), "total": len(steps)}
                if display:
                    ref["display_config"] = display
                metadata[id_, kind] = ref
            return metadata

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
