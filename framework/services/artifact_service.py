"""
Artifact service for managing interactive UI component artifacts.

Artifacts are first-class, backend-managed entities representing interactive
UI components (email drafts, meeting schedulers, etc.) with structured content
and user interaction state.
"""
import uuid
from datetime import datetime, timezone
from typing import Any

from framework.database.base import ArtifactData
from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


class ArtifactService:
    """Service for managing artifacts and their states."""

    @staticmethod
    async def create_artifact(
        conversation_id: str,
        artifact_type: str,
        content: dict[str, Any],
        created_by_part_id: str,
        artifact_id: str | None = None,
        state: dict[str, Any] | None = None,
    ) -> ArtifactData:
        """Create a new artifact.
        
        Args:
            conversation_id: The conversation this artifact belongs to
            artifact_type: Type of artifact (e.g., "draft_email", "draft_meeting_invite")
            content: Structured artifact data (to, subject, body, etc.)
            created_by_part_id: The agent call_id / part that created this artifact
            artifact_id: Optional custom ID (generates "art_" prefixed UUID if not provided)
            state: Optional initial state (defaults to empty dict)
        
        Returns:
            The created ArtifactData
        """
        artifact = ArtifactData(
            artifact_id=artifact_id or f"art_{uuid.uuid4().hex[:12]}",
            conversation_id=conversation_id,
            artifact_type=artifact_type,
            content=content,
            state=state or {},
            created_by_part_id=created_by_part_id,
            updated_by_part_id=None,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        db = await get_database()
        return await db.create_artifact(artifact)

    @staticmethod
    async def get_artifact(artifact_id: str) -> ArtifactData | None:
        """Get an artifact by ID."""
        db = await get_database()
        return await db.get_artifact(artifact_id)

    @staticmethod
    async def get_artifacts_by_conversation(conversation_id: str) -> list[ArtifactData]:
        """Get all artifacts for a conversation."""
        db = await get_database()
        return await db.get_artifacts_by_conversation(conversation_id)

    @staticmethod
    async def update_artifact_state(
        artifact_id: str,
        state: dict[str, Any],
    ) -> ArtifactData | None:
        """Update an artifact's state (user interaction state).
        
        This is called when users interact with artifacts (e.g., clicking "Send"
        on an email draft). The state is merged with existing state.
        
        Args:
            artifact_id: The artifact to update
            state: State to merge (e.g., {"sent": true, "sent_at": "2026-01-24T10:30:00Z"})
        
        Returns:
            Updated ArtifactData or None if artifact not found
        """
        db = await get_database()
        return await db.update_artifact_state(artifact_id, state)

    @staticmethod
    async def update_artifact_state_for_user(
        artifact_id: str,
        state: dict[str, Any],
        user_id: str,
    ) -> ArtifactData | None:
        """Update artifact state only when artifact is accessible to user.

        Returns None when the artifact does not exist or is not accessible.
        """
        db = await get_database()
        artifact = await db.get_artifact(artifact_id)
        if not artifact:
            return None

        has_access = await db.verify_conversation_access(artifact.conversation_id, user_id)
        if not has_access:
            return None

        return await db.update_artifact_state(artifact_id, state)

    @staticmethod
    async def update_artifact_content(
        artifact_id: str,
        content: dict[str, Any],
        updated_by_part_id: str,
    ) -> ArtifactData | None:
        """Update an artifact's content (agent updating an existing artifact).
        
        This is called when the agent updates an existing artifact (e.g., revising
        an email draft). The content is replaced entirely.
        
        Args:
            artifact_id: The artifact to update
            content: New content to replace existing content
            updated_by_part_id: The agent call_id / part that made this update
        
        Returns:
            Updated ArtifactData or None if artifact not found
        """
        db = await get_database()
        return await db.update_artifact_content(
            artifact_id, content, updated_by_part_id
        )

    @staticmethod
    async def update_artifact_content_for_user(
        artifact_id: str,
        content: dict[str, Any],
        updated_by_part_id: str,
        user_id: str,
    ) -> ArtifactData | None:
        """Update artifact content only when artifact is accessible to user.

        Returns None when the artifact does not exist or is not accessible.
        """
        db = await get_database()
        artifact = await db.get_artifact(artifact_id)
        if not artifact:
            return None

        has_access = await db.verify_conversation_access(artifact.conversation_id, user_id)
        if not has_access:
            return None

        return await db.update_artifact_content(
            artifact_id, content, updated_by_part_id
        )

    @staticmethod
    async def get_artifacts_for_context(conversation_id: str) -> list[dict[str, Any]]:
        """Get artifacts with their action timeline for context building.
        
        This method is used by the context builder to extract artifact actions
        that occurred between messages. It returns artifacts with their states
        and timestamps formatted for injection into the LLM context.
        
        Args:
            conversation_id: The conversation to get artifacts for
        
        Returns:
            List of artifact data with action information
        """
        artifacts = await ArtifactService.get_artifacts_by_conversation(conversation_id)
        
        result = []
        for artifact in artifacts:
            artifact_info = {
                "artifact_id": artifact.artifact_id,
                "artifact_type": artifact.artifact_type,
                "content": artifact.content,
                "state": artifact.state,
                "created_at": artifact.created_at,
                "updated_at": artifact.updated_at,
                "actions": [],
            }
            
            # Extract actions from state (fields ending in _at are timestamps)
            if artifact.state:
                for key, value in artifact.state.items():
                    if key.endswith("_at") and value:
                        # This is a timestamp field, derive action name
                        action_name = key[:-3]  # Remove "_at" suffix
                        artifact_info["actions"].append({
                            "action": action_name,
                            "timestamp": value,
                            "artifact_id": artifact.artifact_id,
                            "artifact_type": artifact.artifact_type,
                        })
            
            result.append(artifact_info)
        
        return result
