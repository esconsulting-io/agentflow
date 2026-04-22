"""
AgentFlow SDK Artifact — per-conversation artifact instances.

For the artifact TYPE catalog see ``agentflow.artifact_type.ArtifactType``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from agentflow.client import Client


@dataclass
class Artifact:
    """SDK handle for a per-conversation artifact instance.

    Example:
        import agentflow as af

        af.Client(endpoint="http://localhost:8000")

        artifact = await af.Artifact.get("artifact-123")
        artifacts = await af.Artifact.list_for_conversation("conv-456")
        await artifact.update_content({"text": "Updated content"})
        docx_bytes = await artifact.download()
    """

    id: str
    conversation_id: str
    artifact_type: str
    content: dict[str, Any] = field(default_factory=dict)
    state: dict[str, Any] = field(default_factory=dict)
    created_at: str | None = None
    updated_at: str | None = None
    _client: Client | None = field(default=None, repr=False, compare=False)

    @classmethod
    def _from_api(cls, data: dict[str, Any], client: Client) -> Artifact:
        return cls(
            id=data.get("id") or data.get("artifact_id", ""),
            conversation_id=data.get("conversation_id", ""),
            artifact_type=data.get("artifact_type", ""),
            content=data.get("content") or {},
            state=data.get("state") or {},
            created_at=data.get("created_at"),
            updated_at=data.get("updated_at"),
            _client=client,
        )

    @property
    def client(self) -> Client:
        return self._client or Client.get_instance()

    @classmethod
    async def get(cls, artifact_id: str, client: Client | None = None) -> Artifact:
        """Get an artifact by ID."""
        client = client or Client.get_instance()
        response = await client.get(f"/api/v1/artifacts/{artifact_id}")
        return cls._from_api(response, client)

    @classmethod
    async def list_for_conversation(cls, conversation_id: str, client: Client | None = None) -> list[Artifact]:
        """List all artifacts in a conversation."""
        client = client or Client.get_instance()
        response = await client.get(f"/api/v1/artifacts/conversation/{conversation_id}")
        rows = response if isinstance(response, list) else response.get("artifacts", [])
        return [cls._from_api(a, client) for a in rows]

    @classmethod
    async def list_types(cls, client: Client | None = None) -> list[dict[str, Any]]:
        """List available artifact type definitions (raw dicts; use ``ArtifactType.list`` for typed)."""
        client = client or Client.get_instance()
        response = await client.get("/api/v1/artifacts/types")
        return response if isinstance(response, list) else response.get("types", [])

    async def update_state(self, state: dict[str, Any]) -> Artifact:
        """Update the artifact state. Returns self with refreshed state."""
        response = await self.client.patch(f"/api/v1/artifacts/{self.id}/state", state)
        self.state = response["state"]
        return self

    async def update_content(self, content: dict[str, Any]) -> Artifact:
        """Update the artifact content. Returns self with refreshed content."""
        response = await self.client.patch(f"/api/v1/artifacts/{self.id}/content", content)
        self.content = response["content"]
        return self

    async def download(self) -> bytes:
        """Download the artifact as a DOCX file."""
        return await self.client.get_bytes(f"/api/v1/artifacts/{self.id}/download")

    async def record_interaction(self, interaction_type: str) -> dict[str, Any]:
        """Record a user interaction (e.g., ``"viewed"``, ``"edited"``, ``"shared"``)."""
        return await self.client.post(
            f"/api/v1/artifacts/{self.id}/interaction",
            {"interaction_type": interaction_type},
        )
