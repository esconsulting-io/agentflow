"""
AgentFlow SDK — artifact type catalog.

Exposes the TYPE catalog (the ``artifacts`` DB table), parallel to ``Skill``
and ``KnowledgeBase``. For per-conversation artifact INSTANCES see
``agentflow.artifact.Artifact``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from agentflow.client import Client


@dataclass
class ArtifactType:
    """SDK handle for the artifact TYPE catalog (catalog CRUD + per-agent attach/detach).

    Distinct from ``agentflow.artifact.Artifact`` which manages per-conversation
    artifact INSTANCES.

    Example:
        import agentflow as af

        af.Client(endpoint="http://localhost:8000")

        types = await af.ArtifactType.list()

        t = await af.ArtifactType.create(
            name="my_briefing",
            description="Weekly account briefing.",
            label="Briefing",
            body="**Briefing:** `<my_briefing>…</my_briefing>`",
        )
        await t.attach_to_agent(agent.id)
    """

    id: str
    name: str
    description: str
    label: str
    icon: str = "sparkles"
    default_status: str = "Draft"
    streaming_status: str = ""
    actions: dict[str, str | None] = field(default_factory=dict)
    supports_streaming: bool = True
    display_mode: str = "panel"
    summarizer_name: str | None = None
    body: str | None = None
    _client: Client | None = field(default=None, repr=False, compare=False)

    @classmethod
    def _from_api(cls, data: dict[str, Any], client: Client) -> ArtifactType:
        return cls(
            id=data.get("id", ""),
            name=data.get("name", ""),
            description=data.get("description", ""),
            label=data.get("label", ""),
            icon=data.get("icon", "sparkles"),
            default_status=data.get("default_status", "Draft"),
            streaming_status=data.get("streaming_status", ""),
            actions=data.get("actions") or {},
            supports_streaming=bool(data.get("supports_streaming", True)),
            display_mode=data.get("display_mode", "panel"),
            summarizer_name=data.get("summarizer_name"),
            body=data.get("body"),
            _client=client,
        )

    @property
    def client(self) -> Client:
        return self._client or Client.get_instance()

    @classmethod
    async def list(cls, client: Client | None = None) -> list[ArtifactType]:
        """List every artifact type in the catalog."""
        client = client or Client.get_instance()
        response = await client.get("/api/v1/artifact-types")
        rows = response if isinstance(response, list) else []
        return [cls._from_api(r, client) for r in rows]

    @classmethod
    async def get(cls, id_or_name: str, client: Client | None = None) -> ArtifactType:
        """Get one artifact type (with body/teaching prompt)."""
        client = client or Client.get_instance()
        response = await client.get(f"/api/v1/artifact-types/{id_or_name}")
        return cls._from_api(response, client)

    @classmethod
    async def list_for_agent(cls, agent_id: str, client: Client | None = None) -> list[ArtifactType]:
        """List artifact types assigned to a specific agent."""
        client = client or Client.get_instance()
        response = await client.get(f"/api/v1/agents/{agent_id}/artifacts")
        rows = response if isinstance(response, list) else []
        return [cls._from_api(r, client) for r in rows]

    @classmethod
    async def create(
        cls,
        name: str,
        description: str,
        label: str,
        body: str = "",
        icon: str = "sparkles",
        default_status: str = "Draft",
        streaming_status: str = "",
        actions: dict[str, str | None] | None = None,
        supports_streaming: bool = True,
        display_mode: str = "panel",
        summarizer_name: str | None = None,
        client: Client | None = None,
    ) -> ArtifactType:
        """Create a new tenant artifact type."""
        client = client or Client.get_instance()
        payload: dict[str, Any] = {
            "name": name,
            "description": description,
            "label": label,
            "body": body,
            "icon": icon,
            "default_status": default_status,
            "streaming_status": streaming_status,
            "actions": actions or {},
            "supports_streaming": supports_streaming,
            "display_mode": display_mode,
            "summarizer_name": summarizer_name,
        }
        response = await client.post("/api/v1/artifact-types", payload)
        return cls._from_api(response, client)

    async def update(
        self,
        description: str | None = None,
        body: str | None = None,
        label: str | None = None,
        icon: str | None = None,
        default_status: str | None = None,
        streaming_status: str | None = None,
        actions: dict[str, str | None] | None = None,
        supports_streaming: bool | None = None,
        display_mode: str | None = None,
        summarizer_name: str | None = None,
    ) -> ArtifactType:
        """Partial update — any field left as ``None`` stays unchanged."""
        payload: dict[str, Any] = {}
        if description is not None:
            payload["description"] = description
        if body is not None:
            payload["body"] = body
        if label is not None:
            payload["label"] = label
        if icon is not None:
            payload["icon"] = icon
        if default_status is not None:
            payload["default_status"] = default_status
        if streaming_status is not None:
            payload["streaming_status"] = streaming_status
        if actions is not None:
            payload["actions"] = actions
        if supports_streaming is not None:
            payload["supports_streaming"] = supports_streaming
        if display_mode is not None:
            payload["display_mode"] = display_mode
        if summarizer_name is not None:
            payload["summarizer_name"] = summarizer_name
        response = await self.client.put(f"/api/v1/artifact-types/{self.id}", payload)
        refreshed = self._from_api(response, self.client)
        # Refresh local fields in place.
        for f in (
            "id",
            "name",
            "description",
            "label",
            "icon",
            "default_status",
            "streaming_status",
            "actions",
            "supports_streaming",
            "display_mode",
            "summarizer_name",
            "body",
        ):
            setattr(self, f, getattr(refreshed, f))
        return self

    async def delete(self) -> None:
        """Delete this artifact type."""
        await self.client.delete(f"/api/v1/artifact-types/{self.id}")

    async def attach_to_agent(self, agent_id: str) -> None:
        """Attach this artifact type to an agent via the ``agent_artifacts`` junction."""
        await self.client.post(f"/api/v1/agents/{agent_id}/artifacts/{self.id}", {})

    async def detach_from_agent(self, agent_id: str) -> None:
        """Detach this artifact type from an agent."""
        await self.client.delete(f"/api/v1/agents/{agent_id}/artifacts/{self.id}")
