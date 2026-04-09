"""
AgentFlow SDK Artifact

Artifacts are structured content objects created during conversations.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from agentflow.client import Client
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


@dataclass
class ArtifactInfo:
    """Artifact metadata."""

    id: str
    conversation_id: str
    artifact_type: str
    content: dict[str, Any] = field(default_factory=dict)
    state: dict[str, Any] = field(default_factory=dict)
    created_at: str | None = None
    updated_at: str | None = None

    @classmethod
    def from_api_response(cls, data: dict[str, Any]) -> ArtifactInfo:
        return cls(
            id=data.get("id") or data.get("artifact_id", ""),
            conversation_id=data.get("conversation_id", ""),
            artifact_type=data.get("artifact_type", ""),
            content=data.get("content") or {},
            state=data.get("state") or {},
            created_at=data.get("created_at"),
            updated_at=data.get("updated_at"),
        )


class Artifact:
    """
    SDK interface for AgentFlow artifacts.

    Artifacts are structured content objects (documents, code, etc.)
    created and managed within conversations.

    Example:
        import agentflow as af

        af.Client(endpoint="http://localhost:8000")

        # Get an artifact
        artifact = await af.Artifact.get("artifact-123")

        # List artifacts in a conversation
        artifacts = await af.Artifact.list_for_conversation("conv-456")

        # Update artifact content
        await artifact.update_content({"text": "Updated content"})

        # Download as DOCX
        docx_bytes = await artifact.download()
    """

    def __init__(self, info: ArtifactInfo, client: Client | None = None):
        self.info = info
        self._client = client or Client.get_instance()

    @property
    def id(self) -> str:
        return self.info.id

    @property
    def conversation_id(self) -> str:
        return self.info.conversation_id

    @property
    def artifact_type(self) -> str:
        return self.info.artifact_type

    @property
    def content(self) -> dict[str, Any]:
        return self.info.content

    @property
    def state(self) -> dict[str, Any]:
        return self.info.state

    # === Class Methods ===

    @classmethod
    async def get(
        cls,
        artifact_id: str,
        client: Client | None = None,
    ) -> Artifact:
        """
        Get an artifact by ID.

        Args:
            artifact_id: Artifact ID
            client: HTTP client (uses global client if not provided)

        Returns:
            Artifact instance
        """
        client = client or Client.get_instance()
        response = await client.get(f"/artifacts/{artifact_id}")
        return cls(ArtifactInfo.from_api_response(response), client)

    @classmethod
    async def list_for_conversation(
        cls,
        conversation_id: str,
        client: Client | None = None,
    ) -> list[Artifact]:
        """
        List all artifacts in a conversation.

        Args:
            conversation_id: Conversation ID
            client: HTTP client (uses global client if not provided)

        Returns:
            List of Artifact instances
        """
        client = client or Client.get_instance()
        response = await client.get(f"/artifacts/conversation/{conversation_id}")
        artifacts = response if isinstance(response, list) else response.get("artifacts", [])
        return [cls(ArtifactInfo.from_api_response(a), client) for a in artifacts]

    @classmethod
    async def list_types(cls, client: Client | None = None) -> list[dict[str, Any]]:
        """
        List available artifact type definitions.

        Args:
            client: HTTP client (uses global client if not provided)

        Returns:
            List of artifact type definitions
        """
        client = client or Client.get_instance()
        response = await client.get("/artifacts/types")
        return response if isinstance(response, list) else response.get("types", [])

    # === Instance Methods ===

    async def update_state(self, state: dict[str, Any]) -> Artifact:
        """
        Update the artifact state.

        Args:
            state: New state dict

        Returns:
            Updated Artifact (self)
        """
        response = await self._client.patch(f"/artifacts/{self.id}/state", state)
        self.info.state = response["state"]
        return self

    async def update_content(self, content: dict[str, Any]) -> Artifact:
        """
        Update the artifact content.

        Args:
            content: New content dict

        Returns:
            Updated Artifact (self)
        """
        response = await self._client.patch(f"/artifacts/{self.id}/content", content)
        self.info.content = response["content"]
        return self

    async def download(self) -> bytes:
        """
        Download the artifact as a DOCX file.

        Returns:
            Raw DOCX bytes
        """
        return await self._client.get_bytes(f"/artifacts/{self.id}/download")

    async def record_interaction(self, interaction_type: str) -> dict[str, Any]:
        """
        Record a user interaction with this artifact.

        Args:
            interaction_type: Type of interaction (e.g., "viewed", "edited", "shared")

        Returns:
            API response
        """
        return await self._client.post(
            f"/artifacts/{self.id}/interaction",
            {"interaction_type": interaction_type},
        )

    def __repr__(self) -> str:
        return f"Artifact(id='{self.id}', type='{self.artifact_type}')"

    def __str__(self) -> str:
        return f"Artifact: {self.artifact_type} ({self.id})"
