"""`client.artifacts.*` — generated artifacts attached to conversations."""

from __future__ import annotations

from typing import Any

from agentflow.models import Artifact
from agentflow.resources._base import AsyncResource


class AsyncArtifactsResource(AsyncResource):
    async def retrieve(self, artifact_id: str) -> Artifact:
        data = await self._transport.get_json(f"/api/v1/artifacts/{artifact_id}")
        return Artifact.model_validate(data)

    async def list_for_conversation(self, conversation_id: str) -> list[Artifact]:
        data = await self._transport.get_json(f"/api/v1/artifacts/conversation/{conversation_id}")
        return [Artifact.model_validate(item) for item in data]

    async def update_state(self, artifact_id: str, *, state: dict[str, Any]) -> Artifact:
        data = await self._transport.patch_json(
            f"/api/v1/artifacts/{artifact_id}/state",
            json_body={"state": state},
        )
        return Artifact.model_validate(data)

    async def update_content(self, artifact_id: str, *, content: Any) -> Artifact:
        data = await self._transport.patch_json(
            f"/api/v1/artifacts/{artifact_id}/content",
            json_body={"content": content},
        )
        return Artifact.model_validate(data)


__all__ = ["AsyncArtifactsResource"]
