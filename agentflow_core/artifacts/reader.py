"""Artifact visibility for the current execution and conversation readers."""

from agentflow_core.artifact_authoring import current_artifact_authoring_scope
from agentflow_core.artifacts.type_names import INTERNAL_ARTIFACT_TYPES
from agentflow_core.database.artifact_read_store import ArtifactReadStore
from agentflow_core.database.base import ArtifactData
from agentflow_core.database.connection import get_database


class ArtifactReader:
    """Resolve visible artifacts without loading the write and action services."""

    @staticmethod
    def is_internal_artifact_type(artifact_type: str) -> bool:
        return artifact_type in INTERNAL_ARTIFACT_TYPES

    @staticmethod
    async def get_artifact(artifact_id: str) -> ArtifactData | None:
        """Get an artifact as the current execution sees it.

        A draft is visible only to the execution that owns it; that execution reads its own draft revision in
        place of the published artifact it revises. Every other reader sees published artifacts only.
        """
        db = await get_database()
        artifact = await ArtifactReadStore(db).get_artifact(artifact_id)
        if artifact is None:
            return None
        scope = current_artifact_authoring_scope()
        if artifact.draft is not None:
            owned = scope is not None and scope.agent_call_id == artifact.draft.owner_call_id
            return artifact if owned else None
        if scope is not None and scope.writes_drafts and scope.conversation_id == artifact.conversation_id:
            revision = await ArtifactReadStore(db).get_artifact_draft_revision(artifact_id, scope.agent_call_id)
            if revision is not None:
                return revision
        return artifact

    @staticmethod
    async def get_artifacts_by_conversation(conversation_id: str) -> list[ArtifactData]:
        """Get all artifacts for a conversation."""
        db = await get_database()
        return await ArtifactReadStore(db).get_artifacts_by_conversation(conversation_id)
