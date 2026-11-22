"""Read only the source agent's available recommendation resources."""

from dataclasses import dataclass
from typing import Any

from sqlalchemy import text

_SKILL_SCOPE = """
    FROM agent_skills a LEFT JOIN skills s
      ON a.skill_id = s.id AND s.is_active = true AND s.available = true
    WHERE a.agent_id = :agent_id AND a.is_active = true
"""
_ARTIFACT_SCOPE = """
    FROM agent_artifacts a LEFT JOIN artifacts r
      ON a.artifact_id = r.id AND r.is_active = true AND r.available = true
    WHERE a.agent_id = :agent_id AND a.is_active = true
"""


@dataclass(frozen=True)
class AgentLabResourceCatalog:
    skill_ids: set[str]
    artifact_ids: set[str]
    skills: list[dict[str, Any]]
    artifacts: list[dict[str, Any]]


async def get_agent_lab_resource_options(
    db: Any,
    agent_id: str,
    *,
    include_body: bool = True,
) -> AgentLabResourceCatalog:
    """Keep raw assignment IDs for evidence; return only active, available direct rows for use."""
    skill_body = "s.body" if include_body else "'' AS body"
    artifact_body = "r.body" if include_body else "'' AS body"
    async with db.async_session_factory() as session:
        skills = (
            (
                await session.execute(
                    text(
                        "SELECT a.skill_id::text AS assigned_id, s.id::text, s.name, "
                        f"s.description, {skill_body}, s.tags, s.required_tools " + _SKILL_SCOPE + " ORDER BY s.name"
                    ),
                    {"agent_id": agent_id},
                )
            )
            .mappings()
            .all()
        )
        artifacts = (
            (
                await session.execute(
                    text(
                        "SELECT a.artifact_id::text AS assigned_id, r.id::text, r.name, r.description, "
                        f"{artifact_body}, r.label " + _ARTIFACT_SCOPE + " ORDER BY r.name"
                    ),
                    {"agent_id": agent_id},
                )
            )
            .mappings()
            .all()
        )
    return AgentLabResourceCatalog(
        skill_ids={row["assigned_id"] for row in skills},
        artifact_ids={row["assigned_id"] for row in artifacts},
        skills=[
            {key: value for key, value in row.items() if key != "assigned_id"}
            for row in skills
            if row["id"] is not None
        ],
        artifacts=[
            {key: value for key, value in row.items() if key != "assigned_id"}
            for row in artifacts
            if row["id"] is not None
        ],
    )


async def get_agent_lab_available_resource_ids(
    db: Any,
    agent_id: str,
    *,
    include_skills: bool,
    include_artifacts: bool,
) -> tuple[set[str], set[str]]:
    """Skill and artifact IDs the source agent is entitled to, including graph-derived ones."""
    if not include_skills and not include_artifacts:
        return set(), set()
    from framework.services.runtime_resource_catalog import runtime_resource_catalog

    resources = await runtime_resource_catalog(db=db, agent_id=agent_id, omit_unavailable_producers=True)
    return (
        {skill.id for skill in resources.skills} if include_skills else set(),
        {artifact.id for artifact in resources.artifacts} if include_artifacts else set(),
    )
