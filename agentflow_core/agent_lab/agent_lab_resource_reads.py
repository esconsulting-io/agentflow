"""Read only the source agent's available recommendation resources."""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy import text

from agentflow_core.runtime_resources.composition import runtime_resource_catalog
from agentflow_core.utils.db_session import session_scope

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

# With `:include_body` false every body reads as ''; the flag binds like any other value.
_SKILLS_SQL = text("""
    SELECT a.skill_id::text AS assigned_id, s.id::text, s.name, s.description,
           CASE WHEN :include_body THEN s.body ELSE '' END AS body, s.tags, s.required_tools
    FROM agent_skills a LEFT JOIN skills s
      ON a.skill_id = s.id AND s.archived_at IS NULL AND s.available = true
    WHERE a.agent_id = :agent_id AND a.archived_at IS NULL
    ORDER BY s.name
""")
_ARTIFACTS_SQL = text("""
    SELECT a.artifact_id::text AS assigned_id, r.id::text, r.name, r.description,
           CASE WHEN :include_body THEN r.body ELSE '' END AS body, r.label
    FROM agent_artifacts a LEFT JOIN artifacts r
      ON a.artifact_id = r.id AND r.archived_at IS NULL AND r.available = true
    WHERE a.agent_id = :agent_id AND a.archived_at IS NULL
    ORDER BY r.name
""")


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
    session: "AsyncSession | None" = None,
) -> AgentLabResourceCatalog:
    """Keep raw assignment IDs for evidence; return only active, available direct rows for use."""
    params = {"agent_id": agent_id, "include_body": include_body}
    async with session_scope(db, session) as read_session:
        skills = (await read_session.execute(_SKILLS_SQL, params)).mappings().all()
        artifacts = (await read_session.execute(_ARTIFACTS_SQL, params)).mappings().all()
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
) -> tuple[set[str], set[str]]:
    """Skill and artifact IDs the source agent is entitled to, including graph-derived ones."""
    resources = await runtime_resource_catalog(db=db, agent_id=agent_id, omit_unavailable_producers=True)
    return (
        {skill.id for skill in resources.skills},
        {artifact.id for artifact in resources.artifacts},
    )
