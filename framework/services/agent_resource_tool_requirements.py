"""Derive tool requirements from an agent's assigned resources."""

from collections.abc import Collection, Sequence
from typing import Any, Literal
import uuid

from sqlalchemy import RowMapping, text
from sqlalchemy.ext.asyncio import AsyncSession

from framework.services.execution_guard import acquire_locks, agent_lock_key
from framework.services.resource_dependencies import ResourceRef, resource_closure, resource_dependencies
from framework.skills.validation import validate_skill_required_tools

AgentResourceType = Literal["knowledge_base", "skill", "artifact"]


class InvalidToolAssignmentsError(ValueError):
    """Raised when a requested tool assignment is invalid."""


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

    Explicit IDs must be active. Missing derived rows are not created: bootstrap
    can seed a producer before all its playbooks have been inserted. One bulk
    read per resource kind and graph depth keeps cost independent of consumers.
    """
    if knowledge_base_ids:
        result = await session.execute(
            text(
                "SELECT id::text FROM knowledge_bases WHERE id = ANY(CAST(:ids AS uuid[])) "
                "AND is_active = true ORDER BY id FOR SHARE"
            ),
            {"ids": knowledge_base_ids},
        )
        missing = set(knowledge_base_ids) - set(result.scalars().all())
        if missing:
            raise ValueError("Knowledge base ids not found, inactive, or unavailable: " + ", ".join(sorted(missing)))
    if not (skill_ids or artifact_ids or tool_ids or tool_names):
        return
    graph = resource_dependencies()
    roots: set[ResourceRef] = {("tool", name) for name in tool_names}
    examined: set[ResourceRef] = set()

    def include(kind: Literal["skill", "artifact"], rows: Sequence[RowMapping]) -> None:
        for row in rows:
            ref = (kind, row["name"])
            examined.add(ref)
            if kind == "skill" and row["is_active"]:
                graph.setdefault(ref, set()).update(
                    ("tool", name) for name in validate_skill_required_tools(row["required_tools"])
                )

    if tool_ids:
        ids = validate_tool_assignment_ids(tool_ids)
        result = await session.execute(
            text("SELECT name FROM tools WHERE id = ANY(CAST(:ids AS uuid[]))"), {"ids": ids}
        )
        roots.update(("tool", name) for name in result.scalars().all())
    tables: dict[Literal["skill", "artifact"], str] = {"skill": "skills", "artifact": "artifacts"}
    selected: dict[Literal["skill", "artifact"], list[str] | None] = {"skill": skill_ids, "artifact": artifact_ids}
    for kind, ids in selected.items():
        table = tables[kind]
        if not ids:
            continue
        extra = ", required_tools" if kind == "skill" else ""
        result = await session.execute(
            text(
                f"SELECT id::text, name, is_active{extra} FROM {table} "
                "WHERE id = ANY(CAST(:ids AS uuid[])) AND is_active = true ORDER BY id FOR SHARE"
            ),
            {"ids": sorted(set(ids))},
        )
        rows = result.mappings().all()
        missing = set(ids) - {row["id"] for row in rows}
        if missing:
            raise ValueError(f"{kind.title()} ids not found or inactive: {', '.join(sorted(missing))}")
        roots.update((kind, row["name"]) for row in rows)
        include(kind, rows)
    while True:
        required = resource_closure(roots, graph)
        pending = {ref for ref in required - examined if ref[0] != "tool"}
        if not pending:
            return
        for kind, table in tables.items():
            names = sorted(name for resource_kind, name in pending if resource_kind == kind)
            if not names:
                continue
            extra = ", required_tools" if kind == "skill" else ""
            result = await session.execute(
                text(
                    f"SELECT name, is_active{extra} FROM {table} "
                    "WHERE name = ANY(CAST(:names AS text[])) ORDER BY name FOR SHARE"
                ),
                {"names": names},
            )
            include(kind, result.mappings().all())
            examined.update((kind, name) for name in names)


async def _current_resource_ids_in_session(
    session: AsyncSession, agent_id: str
) -> tuple[list[str], list[str], list[str], list[str]]:
    rows = await session.execute(
        text("""
            SELECT
                ARRAY(
                    SELECT at.tool_id::text FROM agent_tools at
                    JOIN tools t ON t.id = at.tool_id
                    WHERE at.agent_id = :agent_id
                      AND at.is_active = true
                      AND t.is_active = true
                ) AS tool_ids,
                ARRAY(
                    SELECT knowledge_base_id::text FROM agent_knowledge_bases
                    WHERE agent_id = :agent_id AND is_active = true
                ) AS kb_ids,
                ARRAY(
                    SELECT skill_id::text FROM agent_skills
                    WHERE agent_id = :agent_id AND is_active = true
                ) AS skill_ids,
                ARRAY(
                    SELECT artifact_id::text FROM agent_artifacts
                    WHERE agent_id = :agent_id AND is_active = true
                ) AS artifact_ids
        """),
        {"agent_id": agent_id},
    )
    row = rows.one()
    return list(row.tool_ids), list(row.kb_ids), list(row.skill_ids), list(row.artifact_ids)


async def resolve_agent_tool_snapshot(
    session: AsyncSession,
    agent_id: str,
    *,
    requested_tool_ids: list[str] | None,
    knowledge_base_ids: list[str] | None = None,
    skill_ids: list[str] | None = None,
    artifact_ids: list[str] | None = None,
) -> tuple[list[str], bool]:
    """Resolve the exact tool snapshot for a partial resource update.

    ``None`` means the field was not part of the request (keep the current
    assignment); a list (even empty) replaces it. The current snapshot is read
    inside the caller's transaction, after taking the agent advisory lock, so a resource attach committed concurrently
    (e.g. a skill attach that converges its required tools) is observed here
    instead of being clobbered by a stale desired list.

    Returns ``(tool_ids, preserve_sources)`` where ``preserve_sources``
    is True when tools were not explicitly requested, so the assignment writer
    keeps existing provenance rather than stamping the snapshot as user-owned.
    """
    await lock_catalog_resource_assignments(
        session,
        knowledge_base_ids=knowledge_base_ids,
        skill_ids=skill_ids,
        artifact_ids=artifact_ids,
        tool_ids=requested_tool_ids,
    )
    await acquire_locks(session, [agent_lock_key(agent_id)])
    current_tool_ids, _kb_ids, _skill_ids, _artifact_ids = await _current_resource_ids_in_session(session, agent_id)
    # The assignment writer converges the full graph after all resource roots
    # are written. Pre-expansion would give implicit tools user provenance.
    return (requested_tool_ids if requested_tool_ids is not None else current_tool_ids), requested_tool_ids is None


async def attach_agent_resource_with_required_tools(
    db: Any,
    agent_id: str,
    *,
    resource_type: AgentResourceType,
    resource_id: str,
) -> None:
    """Atomically attach one resource and converge its required tools."""
    async with db.async_session_factory() as session:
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
            await db.assign_knowledge_base(agent_id, resource_id, session=session)
        await session.commit()
