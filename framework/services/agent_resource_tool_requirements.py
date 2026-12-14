"""Derive tool requirements from an agent's assigned resources."""

from collections.abc import Collection, Sequence
from typing import Any, Literal
import uuid

from sqlalchemy import RowMapping, text
from sqlalchemy.ext.asyncio import AsyncSession

from framework.agent_configuration_errors import AgentConfigurationConflict
from framework.domain_errors import DomainOperationError
from framework.knowledge.knowledge_base_assignments import (
    KnowledgeBaseAssignmentAuthorizer,
    validate_knowledge_base_ids,
)
from framework.services.execution_locks import acquire_locks, agent_lock_key
from framework.services.resource_dependencies import ResourceRef, resource_closure, resource_dependencies
from framework.skills.validation import (
    validate_skill_required_artifacts,
    validate_skill_required_skills,
    validate_skill_required_tools,
)
from framework.utils.db_session import session_scope

AgentResourceType = Literal["knowledge_base", "skill", "artifact"]

# One complete statement per catalog kind, so no table or column name is interpolated at runtime.
_CATALOG_RESOURCES_BY_ID_SQL: dict[Literal["skill", "artifact"], str] = {
    "skill": (
        "SELECT id::text, name, archived_at IS NULL AS live, required_tools, required_artifacts, required_skills "
        "FROM skills WHERE id = ANY(CAST(:ids AS uuid[])) AND archived_at IS NULL ORDER BY id FOR SHARE"
    ),
    "artifact": (
        "SELECT id::text, name, (archived_at IS NULL) AS is_active FROM artifacts "
        "WHERE id = ANY(CAST(:ids AS uuid[])) AND archived_at IS NULL ORDER BY id FOR SHARE"
    ),
}
_CATALOG_RESOURCES_BY_NAME_SQL: dict[Literal["skill", "artifact"], str] = {
    "skill": (
        "SELECT name, archived_at IS NULL AS live, required_tools, required_artifacts, required_skills FROM skills "
        "WHERE name = ANY(CAST(:names AS text[])) ORDER BY name FOR SHARE"
    ),
    "artifact": (
        "SELECT name, (archived_at IS NULL) AS is_active FROM artifacts "
        "WHERE name = ANY(CAST(:names AS text[])) ORDER BY name FOR SHARE"
    ),
}


class InvalidToolAssignmentsError(ValueError):
    """Raised when a requested tool assignment is invalid."""


class PrivateToolAssignmentError(DomainOperationError):
    """A private tool was assigned to an agent its creator did not create."""

    def __init__(self, tool_ids: list[str]) -> None:
        self.tool_ids = tool_ids
        super().__init__(
            "conflict",
            f"Tools {', '.join(tool_ids)} are private to their creator and go only on agents they created; a tenant "
            "admin shares a tool with the workspace before it is assigned to anyone else's agent.",
        )


async def require_private_tools_stay_with_their_creator(
    session: AsyncSession, grants: Collection[tuple[str, str]]
) -> None:
    """A private tool is granted only to agents its creator created, whoever or whatever grants it.

    ``grants`` are ``(agent_id, tool_id)`` pairs. Share-locks the tool rows, so an un-share either waits for this
    transaction's grants or commits first and is seen here.
    """
    if not grants:
        return
    tools = (
        await session.execute(
            text(
                "SELECT id::text AS id, created_by_user_id FROM tools "
                "WHERE id = ANY(CAST(:ids AS uuid[])) AND NOT is_public ORDER BY id FOR SHARE"
            ),
            {"ids": sorted({tool_id for _, tool_id in grants})},
        )
    ).all()
    if not tools:
        return
    creator_of_tool = {tool.id: tool.created_by_user_id for tool in tools}
    agents = await session.execute(
        text("SELECT id, created_by_user_id FROM agents WHERE id = ANY(CAST(:ids AS text[]))"),
        {"ids": sorted({agent_id for agent_id, tool_id in grants if tool_id in creator_of_tool})},
    )
    creator_of_agent = {agent.id: agent.created_by_user_id for agent in agents}
    if stranded := sorted(
        {
            tool_id
            for agent_id, tool_id in grants
            if tool_id in creator_of_tool
            and (creator_of_tool[tool_id] is None or creator_of_agent.get(agent_id) != creator_of_tool[tool_id])
        }
    ):
        raise PrivateToolAssignmentError(stranded)


def validate_tool_assignment_ids(tool_ids: list[str]) -> list[str]:
    seen: set[str] = set()
    for index, tool_id in enumerate(tool_ids):
        if not isinstance(tool_id, str):
            raise InvalidToolAssignmentsError(f"tool_ids[{index}] must be a canonical UUID string")
        try:
            parsed = uuid.UUID(tool_id)
        except ValueError as exc:
            raise InvalidToolAssignmentsError(f"tool_ids[{index}] must be a canonical UUID string") from exc
        if str(parsed) != tool_id:
            raise InvalidToolAssignmentsError(f"tool_ids[{index}] must use canonical UUID form")
        if tool_id in seen:
            raise InvalidToolAssignmentsError(f"Duplicate tool id at index {index}: {tool_id}")
        seen.add(tool_id)
    return list(tool_ids)


async def lock_catalog_resource_assignments(
    session: AsyncSession,
    *,
    knowledge_base_ids: list[str] | None = None,
    skill_ids: list[str] | None = None,
    artifact_ids: list[str] | None = None,
    tool_ids: list[str] | None = None,
    tool_names: Collection[str] = (),
) -> None:
    """Lock the selected graph before agent/tool locks and read edges under SHARE.

    Explicit KB/skill/artifact IDs must be active. Tool IDs expand the graph;
    the assignment writer validates their exact selection under its locks,
    retaining previously assigned catalog-disabled tools. Missing derived rows
    are not created: bootstrap can seed a producer before its playbooks. One bulk
    read per resource kind and graph depth keeps cost independent of consumers.
    """
    if knowledge_base_ids:
        result = await session.execute(
            text(
                "SELECT id::text FROM knowledge_bases WHERE id = ANY(CAST(:ids AS uuid[])) "
                "AND published_at IS NOT NULL AND archived_at IS NULL ORDER BY id FOR SHARE"
            ),
            {"ids": knowledge_base_ids},
        )
        missing = set(knowledge_base_ids) - set(result.scalars().all())
        if missing:
            raise AgentConfigurationConflict(
                "Knowledge base ids not found, inactive, or unavailable: " + ", ".join(sorted(missing))
            )
    if not (skill_ids or artifact_ids or tool_ids or tool_names):
        return
    graph = resource_dependencies()
    roots: set[ResourceRef] = {("tool", name) for name in tool_names}
    examined: set[ResourceRef] = set()

    def include(kind: Literal["skill", "artifact"], rows: Sequence[RowMapping]) -> None:
        for row in rows:
            ref = (kind, row["name"])
            examined.add(ref)
            if kind == "skill" and row["live"]:
                graph.setdefault(ref, set()).update(
                    ("tool", name) for name in validate_skill_required_tools(row["required_tools"])
                )
                graph[ref].update(
                    ("artifact", name) for name in validate_skill_required_artifacts(row["required_artifacts"])
                )
                graph[ref].update(("skill", name) for name in validate_skill_required_skills(row["required_skills"]))

    if tool_ids:
        ids = validate_tool_assignment_ids(tool_ids)
        result = await session.execute(
            text("SELECT name FROM tools WHERE id = ANY(CAST(:ids AS uuid[]))"), {"ids": ids}
        )
        roots.update(("tool", name) for name in result.scalars().all())
    selected: dict[Literal["skill", "artifact"], list[str] | None] = {"skill": skill_ids, "artifact": artifact_ids}
    for kind, ids in selected.items():
        if not ids:
            continue
        result = await session.execute(text(_CATALOG_RESOURCES_BY_ID_SQL[kind]), {"ids": sorted(set(ids))})
        rows = result.mappings().all()
        missing = set(ids) - {row["id"] for row in rows}
        if missing:
            raise AgentConfigurationConflict(f"{kind.title()} ids not found or inactive: {', '.join(sorted(missing))}")
        roots.update((kind, row["name"]) for row in rows)
        include(kind, rows)
    while True:
        required = resource_closure(roots, graph)
        pending = {ref for ref in required - examined if ref[0] != "tool"}
        if not pending:
            return
        for kind, statement in _CATALOG_RESOURCES_BY_NAME_SQL.items():
            names = sorted(name for resource_kind, name in pending if resource_kind == kind)
            if not names:
                continue
            result = await session.execute(text(statement), {"names": names})
            include(kind, result.mappings().all())
            examined.update((kind, name) for name in names)


async def attach_agent_resource_with_required_tools(
    db: Any,
    agent_id: str,
    *,
    resource_type: AgentResourceType,
    resource_id: str,
    authorize_kb_assignment: KnowledgeBaseAssignmentAuthorizer | None = None,
    session: AsyncSession | None = None,
) -> None:
    """Atomically attach one resource root and converge the tools its graph requires.

    Derived skills and artifacts are composed at runtime, never persisted here.
    """
    owns_session = session is None
    async with session_scope(db, session) as session:
        await lock_catalog_resource_assignments(
            session,
            knowledge_base_ids=[resource_id] if resource_type == "knowledge_base" else None,
            skill_ids=[resource_id] if resource_type == "skill" else None,
            artifact_ids=[resource_id] if resource_type == "artifact" else None,
        )
        await acquire_locks(session, [agent_lock_key(agent_id)])
        if resource_type == "skill":
            await db.assign_skill(agent_id, resource_id, session=session)
        elif resource_type == "artifact":
            await db.assign_artifact(agent_id, resource_id, session=session)
        else:
            try:
                await validate_knowledge_base_ids(
                    db,
                    [resource_id],
                    agent_id=agent_id,
                    session=session,
                    lock_for_assignment=True,
                    authorize_assignment=authorize_kb_assignment,
                )
            except ValueError as exc:
                # The validator also inspects retained assignments that were not
                # submitted by this caller. Never echo those identifiers through
                # the catalog attach endpoint.
                raise ValueError("Knowledge base assignment could not be updated.") from exc
            await db.assign_knowledge_base(agent_id, resource_id, session=session)
        if owns_session:
            await session.commit()
