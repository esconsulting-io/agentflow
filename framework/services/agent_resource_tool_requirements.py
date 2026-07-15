"""Derive tool requirements from an agent's assigned resources."""

from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from framework.knowledge.kb_capabilities import KB_CAPABILITY_TOOL_NAMES
from framework.services.execution_guard import acquire_locks, agent_lock_key
from framework.skills.validation import validate_skill_required_any_tools, validate_skill_required_tools
from framework.tools.catalog import ARTIFACT_LOADER_TOOL_NAME, SKILL_LOADER_TOOL_NAME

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


async def _expand_required_tool_ids_in_session(
    session: AsyncSession,
    *,
    agent_id: str | None = None,
    tool_ids: list[str],
    kb_ids: list[str],
    skill_ids: list[str],
    artifact_ids: list[str],
) -> list[str]:
    """Add exact active tool IDs required by the proposed resource set."""
    required_names: list[str] = []
    required_any_groups: list[list[str]] = []
    if kb_ids:
        required_names.extend(KB_CAPABILITY_TOOL_NAMES)
    if skill_ids:
        required_names.append(SKILL_LOADER_TOOL_NAME)
    if artifact_ids:
        required_names.append(ARTIFACT_LOADER_TOOL_NAME)

    if skill_ids:
        # ``enabled`` is runtime visibility, not referential integrity: an assigned
        # skill still requires its tools even while catalog-disabled, so requirements
        # follow assignment (``is_active``) and ignore the ``enabled`` flag.
        skill_rows = await session.execute(
            text("""
                SELECT name, required_tools, required_any_tools
                FROM skills
                WHERE id::text = ANY(CAST(:skill_ids AS text[])) AND is_active = true
                ORDER BY lower(name), id
            """),
            {"skill_ids": skill_ids},
        )
        for row in skill_rows.fetchall():
            required_names.extend(validate_skill_required_tools(row.required_tools))
            any_names = validate_skill_required_any_tools(row.required_any_tools)
            if any_names:
                required_any_groups.append(any_names)

    selected_rows = await session.execute(
        text("SELECT id::text, name FROM tools WHERE id::text = ANY(CAST(:tool_ids AS text[])) AND is_active = true"),
        {"tool_ids": tool_ids},
    )
    selected_names = {row.name for row in selected_rows.fetchall()}
    related_sub_agent_names: set[str] = set()
    if agent_id is not None:
        related_sub_agent_rows = await session.execute(
            text("""
                SELECT child.name
                FROM agent_subagents relationship
                JOIN agents child ON child.id = relationship.child_id AND child.is_active = true
                WHERE relationship.parent_id = :agent_id AND relationship.is_active = true
            """),
            {"agent_id": agent_id},
        )
        related_sub_agent_names = {row.name for row in related_sub_agent_rows.fetchall()}

    ordered_names = list(dict.fromkeys(required_names))
    # A ``required_any`` group is satisfied by any alternative the agent already
    # gets, whether selected directly or guaranteed via the required set (e.g. a
    # KB attaching ``retrieval``), so an already-guaranteed alternative must not
    # trigger a redundant extra assignment.
    satisfied_names = selected_names.union(related_sub_agent_names, ordered_names)
    alternative_names = [
        name
        for alternatives in required_any_groups
        if not satisfied_names.intersection(alternatives)
        for name in alternatives
    ]
    lookup_names = list(dict.fromkeys([*ordered_names, *alternative_names]))
    if not lookup_names:
        return list(tool_ids)
    tool_rows = await session.execute(
        text("SELECT id::text, name FROM tools WHERE name = ANY(CAST(:tool_names AS text[])) AND is_active = true"),
        {"tool_names": lookup_names},
    )
    ids_by_name = {row.name: row.id for row in tool_rows.fetchall()}

    missing_names = [name for name in ordered_names if name not in ids_by_name and name not in related_sub_agent_names]
    missing_alternatives: list[str] = []
    for alternatives in required_any_groups:
        if satisfied_names.intersection(alternatives):
            continue
        selected_alternative = next((name for name in alternatives if name in ids_by_name), None)
        if selected_alternative is None:
            missing_alternatives.append(f"one of ({', '.join(alternatives)})")
            continue
        ordered_names.append(selected_alternative)
    if missing_names or missing_alternatives:
        missing = [*missing_names, *missing_alternatives]
        raise ValueError(f"Required tools are missing or inactive: {', '.join(missing)}")

    expanded = list(tool_ids)
    selected_ids = set(expanded)
    for name in ordered_names:
        # KB convergence owns implicit capability rows; explicit ids are already in ``expanded``.
        if name in related_sub_agent_names or (kb_ids and name in KB_CAPABILITY_TOOL_NAMES):
            continue
        tool_id = ids_by_name[name]
        if tool_id not in selected_ids:
            expanded.append(tool_id)
            selected_ids.add(tool_id)
    return expanded


async def expand_required_tool_ids(
    db: Any,
    *,
    agent_id: str | None = None,
    tool_ids: list[str],
    kb_ids: list[str],
    skill_ids: list[str],
    artifact_ids: list[str],
) -> list[str]:
    """Add exact active tool IDs required by the proposed resource set."""
    async with db.async_session_factory() as session:
        return await _expand_required_tool_ids_in_session(
            session,
            agent_id=agent_id,
            tool_ids=tool_ids,
            kb_ids=kb_ids,
            skill_ids=skill_ids,
            artifact_ids=artifact_ids,
        )


async def resolve_agent_tool_snapshot(
    session: AsyncSession,
    agent_id: str,
    *,
    requested_tool_ids: list[str] | None,
    requested_kb_ids: list[str] | None,
    requested_skill_ids: list[str] | None,
    requested_artifact_ids: list[str] | None,
) -> tuple[list[str], bool]:
    """Resolve the exact tool snapshot for a partial resource update.

    ``None`` means the field was not part of the request (keep the current
    assignment); a list (even empty) replaces it. The current snapshot is read
    and required tools are expanded inside the caller's transaction, after
    taking the agent advisory lock, so a resource attach committed concurrently
    (e.g. a skill attach that converges its required tools) is observed here
    instead of being clobbered by a stale desired list.

    Returns ``(expanded_tool_ids, preserve_sources)`` where ``preserve_sources``
    is True when tools were not explicitly requested, so the assignment writer
    keeps existing provenance rather than stamping the snapshot as user-owned.
    """
    await acquire_locks(session, [agent_lock_key(agent_id)])
    current_tool_ids, current_kb_ids, current_skill_ids, current_artifact_ids = await _current_resource_ids_in_session(
        session, agent_id
    )
    expansion_kb_ids = []
    if requested_tool_ids is not None:
        expansion_kb_ids = requested_kb_ids if requested_kb_ids is not None else current_kb_ids
    expanded = await _expand_required_tool_ids_in_session(
        session,
        agent_id=agent_id,
        tool_ids=requested_tool_ids if requested_tool_ids is not None else current_tool_ids,
        kb_ids=expansion_kb_ids,
        skill_ids=requested_skill_ids if requested_skill_ids is not None else current_skill_ids,
        artifact_ids=requested_artifact_ids if requested_artifact_ids is not None else current_artifact_ids,
    )
    return expanded, requested_tool_ids is None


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
        tool_ids, kb_ids, skill_ids, artifact_ids = await _current_resource_ids_in_session(session, agent_id)
        proposed_kb_ids = _with_resource_id(kb_ids, resource_id) if resource_type == "knowledge_base" else kb_ids
        proposed_skill_ids = _with_resource_id(skill_ids, resource_id) if resource_type == "skill" else skill_ids
        proposed_artifact_ids = (
            _with_resource_id(artifact_ids, resource_id) if resource_type == "artifact" else artifact_ids
        )
        expanded_tool_ids = await _expand_required_tool_ids_in_session(
            session,
            agent_id=agent_id,
            tool_ids=tool_ids,
            kb_ids=proposed_kb_ids,
            skill_ids=proposed_skill_ids,
            artifact_ids=proposed_artifact_ids,
        )

        # KB capability convergence owns its assignment marker and respects a
        # durable user disable, so do not pre-create those rows as user-owned.
        # Skill/artifact requirements have no separate lifecycle owner and are
        # therefore added through the preserve-source snapshot path.
        await db.replace_agent_assignments_in_session(
            session,
            agent_id,
            tool_ids=None if resource_type == "knowledge_base" else expanded_tool_ids,
            kb_ids=proposed_kb_ids if resource_type == "knowledge_base" else None,
            skill_ids=proposed_skill_ids if resource_type == "skill" else None,
            artifact_ids=[resource_id] if resource_type == "artifact" else None,
            preserve_existing_tool_sources=True,
            add_artifact_ids=resource_type == "artifact",
        )
        await session.commit()
