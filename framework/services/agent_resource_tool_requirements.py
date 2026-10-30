"""Derive tool requirements from an agent's assigned resources."""

from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from framework.services.execution_guard import acquire_locks, agent_lock_key
from framework.services.knowledge_base_assignments import validate_knowledge_base_ids

AgentResourceType = Literal["knowledge_base", "skill", "artifact"]


class InvalidToolAssignmentsError(ValueError):
    """Raised when a requested tool assignment is invalid."""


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
    await acquire_locks(session, [agent_lock_key(agent_id)])
    current_tool_ids, _kb_ids, _skill_ids, _artifact_ids = await _current_resource_ids_in_session(session, agent_id)
    # The assignment writer converges the full graph after all resource roots
    # are written. Pre-expansion would give implicit tools user provenance.
    return (requested_tool_ids if requested_tool_ids is not None else current_tool_ids), requested_tool_ids is None


def _with_resource_id(current_ids: list[str], resource_id: str) -> list[str]:
    if resource_id in current_ids:
        return current_ids
    return [*current_ids, resource_id]


async def attach_agent_resource_with_required_tools(
    db: Any,
    agent_id: str,
    *,
    resource_type: AgentResourceType,
    resource_id: str,
) -> None:
    """Atomically attach one resource and converge its required tools."""
    async with db.async_session_factory() as session:
        await acquire_locks(session, [agent_lock_key(agent_id)])
        _tool_ids, kb_ids, skill_ids, _artifact_ids = await _current_resource_ids_in_session(session, agent_id)
        proposed_kb_ids = _with_resource_id(kb_ids, resource_id) if resource_type == "knowledge_base" else kb_ids
        if resource_type == "knowledge_base":
            proposed_kb_ids = await validate_knowledge_base_ids(
                db,
                proposed_kb_ids,
                agent_id=agent_id,
                session=session,
                lock_for_assignment=True,
            )
        proposed_skill_ids = _with_resource_id(skill_ids, resource_id) if resource_type == "skill" else skill_ids
        await db.replace_agent_assignments_in_session(
            session,
            agent_id,
            tool_ids=None,
            kb_ids=proposed_kb_ids if resource_type == "knowledge_base" else None,
            skill_ids=proposed_skill_ids if resource_type == "skill" else None,
            artifact_ids=[resource_id] if resource_type == "artifact" else None,
            preserve_existing_tool_sources=True,
            add_artifact_ids=resource_type == "artifact",
        )
        await session.commit()
