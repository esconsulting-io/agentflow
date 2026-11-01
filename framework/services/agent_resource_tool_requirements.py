"""Derive tool requirements from an agent's assigned resources."""

from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from framework.knowledge.kb_capabilities import KB_CAPABILITY_TOOL_NAMES
from framework.services.execution_guard import acquire_locks, agent_lock_key
from framework.services.knowledge_base_assignments import (
    KnowledgeBaseAssignmentAuthorizer,
    runtime_visible_knowledge_base_ids,
    validate_knowledge_base_ids,
)
from framework.skills.validation import validate_skill_required_artifacts, validate_skill_required_tools
from framework.tools.catalog import (
    ARTIFACT_LOADER_TOOL_NAME,
    MCP_RESOURCE_TOOL_NAMES,
    MCP_SERVER_TOOL_SOURCE,
    SKILL_LOADER_TOOL_NAME,
)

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
    tool_ids: list[str],
    kb_ids: list[str],
    skill_ids: list[str],
    artifact_ids: list[str],
) -> list[str]:
    """Add exact active tool IDs required by the proposed resource set."""
    required_names: list[str] = []
    if kb_ids:
        required_names.extend(KB_CAPABILITY_TOOL_NAMES)
    if skill_ids:
        required_names.append(SKILL_LOADER_TOOL_NAME)
    if artifact_ids:
        required_names.append(ARTIFACT_LOADER_TOOL_NAME)
    if tool_ids:
        has_mcp_tool = await session.scalar(
            text("""
                SELECT EXISTS (
                    SELECT 1 FROM tools
                    WHERE id::text = ANY(CAST(:tool_ids AS text[])) AND source = :source AND is_active = true
                )
            """),
            {"tool_ids": tool_ids, "source": MCP_SERVER_TOOL_SOURCE},
        )
        if has_mcp_tool:
            required_names.extend(MCP_RESOURCE_TOOL_NAMES)

    if skill_ids:
        # ``enabled`` is runtime visibility, not referential integrity: an assigned
        # skill still requires its tools even while catalog-disabled, so requirements
        # follow assignment (``is_active``) and ignore the ``enabled`` flag.
        skill_rows = await session.execute(
            text("""
                SELECT required_tools
                FROM skills
                WHERE id::text = ANY(CAST(:skill_ids AS text[])) AND is_active = true
            """),
            {"skill_ids": skill_ids},
        )
        for row in skill_rows.fetchall():
            required_names.extend(validate_skill_required_tools(row.required_tools))

    ordered_names = list(dict.fromkeys(required_names))
    if not ordered_names:
        return list(tool_ids)

    tool_rows = await session.execute(
        text("SELECT id::text, name FROM tools WHERE name = ANY(CAST(:tool_names AS text[])) AND is_active = true"),
        {"tool_names": ordered_names},
    )
    ids_by_name = {row.name: row.id for row in tool_rows.fetchall()}

    missing = [name for name in ordered_names if name not in ids_by_name]
    if missing:
        raise ValueError(f"Required tools are missing or inactive: {', '.join(missing)}")

    expanded = list(tool_ids)
    selected_ids = set(expanded)
    for name in ordered_names:
        # KB convergence owns implicit capability rows; explicit ids are already in ``expanded``.
        if kb_ids and name in KB_CAPABILITY_TOOL_NAMES:
            continue
        tool_id = ids_by_name[name]
        if tool_id not in selected_ids:
            expanded.append(tool_id)
            selected_ids.add(tool_id)
    return expanded


async def expand_required_tool_ids(
    db: Any,
    *,
    tool_ids: list[str],
    kb_ids: list[str],
    skill_ids: list[str],
    artifact_ids: list[str],
) -> list[str]:
    """Add exact active tool IDs required by the proposed resource set."""
    async with db.async_session_factory() as session:
        return await _expand_required_tool_ids_in_session(
            session,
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
        tool_ids=requested_tool_ids if requested_tool_ids is not None else current_tool_ids,
        kb_ids=expansion_kb_ids,
        skill_ids=requested_skill_ids if requested_skill_ids is not None else current_skill_ids,
        artifact_ids=requested_artifact_ids if requested_artifact_ids is not None else current_artifact_ids,
    )
    return expanded, requested_tool_ids is None


async def _required_artifact_ids_in_session(session: AsyncSession, skill_id: str) -> list[str]:
    """Exact active artifact ids for the artifact types one skill teaches."""
    row = (
        await session.execute(
            text("SELECT required_artifacts FROM skills WHERE id::text = :skill_id AND is_active = true"),
            {"skill_id": skill_id},
        )
    ).one_or_none()
    if row is None:
        raise ValueError(f"Skill is missing or inactive: {skill_id}")
    required_names = validate_skill_required_artifacts(row.required_artifacts)
    if not required_names:
        return []
    artifact_rows = await session.execute(
        text("SELECT id::text, name FROM artifacts WHERE name = ANY(CAST(:names AS text[])) AND is_active = true"),
        {"names": required_names},
    )
    ids_by_name = {artifact.name: artifact.id for artifact in artifact_rows.fetchall()}
    missing = [name for name in required_names if name not in ids_by_name]
    if missing:
        raise ValueError(f"Required artifacts are missing or inactive: {', '.join(missing)}")
    return [ids_by_name[name] for name in required_names]


async def converge_agent_required_tools(db: Any, agent_id: str) -> None:
    """Add the tools the agent's current tools and resources require, keeping existing assignment sources."""
    async with db.async_session_factory() as session:
        await acquire_locks(session, [agent_lock_key(agent_id)])
        tool_ids, _kb_ids, skill_ids, artifact_ids = await _current_resource_ids_in_session(session, agent_id)
        # KB capability rows have their own convergence owner, which respects a durable user disable.
        expanded_tool_ids = await _expand_required_tool_ids_in_session(
            session, tool_ids=tool_ids, kb_ids=[], skill_ids=skill_ids, artifact_ids=artifact_ids
        )
        if expanded_tool_ids == tool_ids:
            return
        await db.replace_agent_assignments_in_session(
            session, agent_id, tool_ids=expanded_tool_ids, preserve_existing_tool_sources=True
        )
        await session.commit()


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
    authorize_kb_assignment: KnowledgeBaseAssignmentAuthorizer | None = None,
) -> None:
    """Atomically attach one resource and converge its required tools and artifacts.

    A skill brings the artifact types it teaches; each of those brings the
    artifact spec loader through the normal artifact tool requirement.
    """
    async with db.async_session_factory() as session:
        await acquire_locks(session, [agent_lock_key(agent_id)])
        tool_ids, kb_ids, skill_ids, artifact_ids = await _current_resource_ids_in_session(session, agent_id)
        if resource_type == "knowledge_base":
            visible_current_kb_ids = runtime_visible_knowledge_base_ids(kb_ids)
            if authorize_kb_assignment is not None and visible_current_kb_ids:
                authorization = await authorize_kb_assignment(visible_current_kb_ids, session)
                visible_current_kb_ids = [
                    kb_id for kb_id in visible_current_kb_ids if kb_id in authorization.readable_ids
                ]
            proposed_kb_ids = _with_resource_id(visible_current_kb_ids, resource_id)
            try:
                proposed_kb_ids = await validate_knowledge_base_ids(
                    db,
                    proposed_kb_ids,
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
        else:
            proposed_kb_ids = kb_ids
        proposed_skill_ids = _with_resource_id(skill_ids, resource_id) if resource_type == "skill" else skill_ids
        if resource_type == "artifact":
            added_artifact_ids = [resource_id]
        elif resource_type == "skill":
            added_artifact_ids = await _required_artifact_ids_in_session(session, resource_id)
        else:
            added_artifact_ids = []
        proposed_artifact_ids = artifact_ids
        for artifact_id in added_artifact_ids:
            proposed_artifact_ids = _with_resource_id(proposed_artifact_ids, artifact_id)
        expanded_tool_ids = await _expand_required_tool_ids_in_session(
            session,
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
            artifact_ids=added_artifact_ids or None,
            preserve_existing_tool_sources=True,
            add_artifact_ids=bool(added_artifact_ids),
        )
        await session.commit()
