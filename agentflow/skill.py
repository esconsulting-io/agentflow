"""
AgentFlow SDK Skill

Provides a read-only interface for discovering and inspecting agent skills (playbooks).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from agentflow.client import Client
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


@dataclass
class SkillInfo:
    """Skill metadata."""

    name: str
    description: str
    agents: list[str] = field(default_factory=list)
    body: str | None = None

    @classmethod
    def from_api_response(cls, data: dict[str, Any]) -> SkillInfo:
        return cls(
            name=data.get("name", ""),
            description=data.get("description", ""),
            agents=data.get("agents") or [],
            body=data.get("body"),
        )


class Skill:
    """
    SDK interface for AgentFlow skills (playbooks).

    Skills are curated operational playbooks that teach agents domain-specific
    workflows. They are read-only — discovered from SKILL.md files on the server.

    Example:
        import agentflow as af

        af.Client(endpoint="http://localhost:8000")

        # List all skills
        skills = await af.Skill.list()
        for skill in skills:
            print(f"{skill.name}: {skill.description}")

        # Get a specific skill with its full playbook
        skill = await af.Skill.get("meetings-agent-playbook")
        print(skill.body)

        # List skills for a specific agent
        agent_skills = await af.Skill.list_for_agent(agent.id)
    """

    def __init__(self, info: SkillInfo, client: Client | None = None):
        self.info = info
        self._client = client or Client.get_instance()

    @property
    def name(self) -> str:
        return self.info.name

    @property
    def description(self) -> str:
        return self.info.description

    @property
    def agents(self) -> list[str]:
        return self.info.agents

    @property
    def body(self) -> str | None:
        return self.info.body

    @classmethod
    async def list(cls, client: Client | None = None) -> list[Skill]:
        """
        List all discovered skills.

        Returns:
            List of Skill instances (without body content)
        """
        client = client or Client.get_instance()
        response = await client.get("/skills")
        skills = response if isinstance(response, list) else []
        return [cls(SkillInfo.from_api_response(s), client) for s in skills]

    @classmethod
    async def get(cls, name: str, client: Client | None = None) -> Skill:
        """
        Get a skill by name, including its full playbook body.

        Args:
            name: Skill name (e.g., "meetings-agent-playbook")

        Returns:
            Skill instance with body content
        """
        client = client or Client.get_instance()
        response = await client.get(f"/skills/{name}")
        return cls(SkillInfo.from_api_response(response), client)

    @classmethod
    async def list_for_agent(
        cls,
        agent_id: str,
        client: Client | None = None,
    ) -> list[Skill]:
        """
        List skills assigned to a specific agent.

        Args:
            agent_id: Agent ID

        Returns:
            List of Skill instances assigned to the agent
        """
        client = client or Client.get_instance()
        response = await client.get(f"/agent/{agent_id}/skills")
        skills = response if isinstance(response, list) else []
        return [cls(SkillInfo.from_api_response(s), client) for s in skills]

    async def get_content(self, file_path: str | None = None) -> str:
        """
        Get the full playbook content, or a support file within the skill.

        Args:
            file_path: Relative path to a support file (None for main playbook)

        Returns:
            Content string
        """
        params = {}
        if file_path:
            params["file_path"] = file_path
        response = await self._client.get(f"/skills/{self.name}/content", params=params or None)
        return response.get("content", "")

    def __repr__(self) -> str:
        return f"Skill(name='{self.name}')"

    def __str__(self) -> str:
        return f"Skill: {self.name}"
