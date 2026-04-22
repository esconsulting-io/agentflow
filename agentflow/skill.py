"""
AgentFlow SDK Skill — operational playbooks the agent can invoke.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from agentflow.client import Client


@dataclass
class Skill:
    """SDK handle for an AgentFlow skill (playbook).

    The catalog is the union of code-shipped ``SKILL.md`` defaults and
    tenant-created rows in the ``skills`` table; ``list``/``get`` returns both.

    Example:
        import agentflow as af

        af.Client(endpoint="http://localhost:8000")

        skills = await af.Skill.list()
        for skill in skills:
            print(f"{skill.name}: {skill.description}")

        skill = await af.Skill.get("meetings-agent-playbook")
        print(skill.body)

        agent_skills = await af.Skill.list_for_agent(agent.id)
    """

    id: str
    name: str
    description: str
    body: str | None = None
    _client: Client | None = field(default=None, repr=False, compare=False)

    @classmethod
    def _from_api(cls, data: dict[str, Any], client: Client) -> Skill:
        return cls(
            id=data.get("id", ""),
            name=data.get("name", ""),
            description=data.get("description", ""),
            body=data.get("body"),
            _client=client,
        )

    @property
    def client(self) -> Client:
        return self._client or Client.get_instance()

    @classmethod
    async def list(cls, client: Client | None = None) -> list[Skill]:
        """List all discovered skills (without body content)."""
        client = client or Client.get_instance()
        response = await client.get("/api/v1/skills")
        return [cls._from_api(s, client) for s in (response if isinstance(response, list) else [])]

    @classmethod
    async def get(cls, name: str, client: Client | None = None) -> Skill:
        """Get a skill by name, including its full playbook body."""
        client = client or Client.get_instance()
        response = await client.get(f"/api/v1/skills/{name}")
        return cls._from_api(response, client)

    @classmethod
    async def list_for_agent(cls, agent_id: str, client: Client | None = None) -> list[Skill]:
        """List skills assigned to a specific agent."""
        client = client or Client.get_instance()
        response = await client.get(f"/api/v1/agents/{agent_id}/skills")
        return [cls._from_api(s, client) for s in (response if isinstance(response, list) else [])]

    @classmethod
    async def create(
        cls,
        name: str,
        description: str,
        body: str = "",
        files: dict[str, str] | None = None,
        client: Client | None = None,
    ) -> Skill:
        """Create a new tenant skill. ``files`` maps relative path → file content."""
        client = client or Client.get_instance()
        payload: dict[str, Any] = {"name": name, "description": description, "body": body}
        if files:
            payload["files"] = files
        response = await client.post("/api/v1/skills", payload)
        return cls._from_api(response, client)

    async def get_content(self, file_path: str | None = None) -> str:
        """Get the full playbook content, or a support file within the skill."""
        params = {"file_path": file_path} if file_path else None
        response = await self.client.get(f"/api/v1/skills/{self.name}/content", params=params)
        return response.get("content", "")

    async def update(
        self,
        description: str | None = None,
        body: str | None = None,
        files: dict[str, str] | None = None,
    ) -> Skill:
        """Update this skill in place. Any field left as ``None`` stays unchanged."""
        payload: dict[str, Any] = {}
        if description is not None:
            payload["description"] = description
        if body is not None:
            payload["body"] = body
        if files is not None:
            payload["files"] = files
        response = await self.client.put(f"/api/v1/skills/{self.id}", payload)
        # Refresh local fields from the server response.
        refreshed = self._from_api(response, self.client)
        self.id = refreshed.id
        self.name = refreshed.name
        self.description = refreshed.description
        self.body = refreshed.body
        return self

    async def delete(self) -> None:
        """Delete this skill."""
        await self.client.delete(f"/api/v1/skills/{self.id}")

    async def attach_to_agent(self, agent_id: str) -> None:
        """Attach this skill to an agent via the ``agent_skills`` junction."""
        await self.client.post(f"/api/v1/agents/{agent_id}/skills/{self.id}", {})

    async def detach_from_agent(self, agent_id: str) -> None:
        """Detach this skill from an agent."""
        await self.client.delete(f"/api/v1/agents/{agent_id}/skills/{self.id}")
