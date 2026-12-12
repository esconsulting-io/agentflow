"""Resolve what a candidate adds to and removes from its agent into the exact setup its run is given.

The changes are saved with the assignment services and always rolled back, so the launcher gets the checks, required
tools and refusals of a real save, and the run gets the rows that save would have left.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import Any, TypedDict
import uuid

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from app.api_errors import ApiError
from app.endpoints.agent_assignment_routes import require_assignment_change
from app.endpoints.artifact_types import ARTIFACT_TYPE_ASSIGNMENT_WRITE_GATE
from app.endpoints.knowledge_bases.authorization import (
    get_authorized_kb_from_database,
    knowledge_base_assignment_authorizer,
)
from app.endpoints.knowledge_bases_catalog import KNOWLEDGE_BASE_ASSIGNMENT_WRITE_GATE
from app.endpoints.prompts import PROMPT_BLOCKS_WRITE_GATE
from app.endpoints.skills import SKILL_ASSIGNMENT_WRITE_GATE
from app.endpoints.tools import TOOL_WRITE_GATE
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.agents.configuration_service import validate_tool_ids
from framework.database.connection import get_database
from framework.database.migration_models import ArtifactModel, SkillModel
from framework.database.proposed_assignments import ASSIGNMENT_COLUMNS, proposed_setup_scope
from framework.error_codes import ErrorCode
from framework.models.candidate_config_overrides import RecordedSetup, ResourceChange, ResourceChanges, recorded_setup
from framework.models.enums import ExecutionType
from framework.models.proposed_setup import AssignmentChange, ProposedSetup, unsaved_skill_id
from framework.models.skill_preview import SkillPreviewRun
from framework.prompts.catalog_projection import load_agent_prompt_block_catalog
from framework.services.agent_catalog_access import AgentResourceNotVisible, require_agent_resource_visibility
from framework.services.agent_resource_tool_requirements import (
    PrivateToolAssignmentError,
    attach_agent_resource_with_required_tools,
)
from framework.services.agent_tool_assignment_service import get_active_agent_tool_assignments
from framework.services.catalog_ownership import CatalogKind, catalog_owners
from framework.services.catalog_scope_policy import can_read_catalog_owner
from framework.services.evaluation_config_integrity import EvaluationConfigurationConflict, capture_configuration
from framework.services.knowledge_base_assignments import validate_knowledge_base_ids
from framework.services.prompt_config_service import get_prompt_config_service
from framework.services.runtime_resource_catalog import runtime_resource_catalog
from framework.services.tool_service import ToolService
from framework.skills.draft import SkillDraftContent
from framework.tools.registry import tool_registry
from framework.utils.db_session import session_scope
from framework.utils.json_types import JsonObject


class AddedToolEffects(TypedDict):
    added_tools_with_effects: list[str]
    added_tools_with_undeclared_effects: list[str]


async def resolve_candidate_setup(
    requested: ResourceChanges,
    prompt_block_ids: list[str],
    unsaved_block_names: Sequence[str],
    *,
    db: Any,
    agent_id: str,
    principal: AuthenticatedPrincipal,
    location: str,
) -> RecordedSetup | None:
    """The setup a run of ``agent_id`` gets from these changes and the saved prompt blocks ``prompt_block_ids`` it
    composes after the agent's own and its unsaved blocks ``unsaved_block_names``; ``None`` when they change nothing.

    ``principal`` is the execution principal, which carries the owner scope the request selected and verified, and
    must be allowed every save the changes stand for, as the assignment routes check it.
    """
    changes_resources = requested != ResourceChanges()
    if not changes_resources and not prompt_block_ids:
        return None
    for write_policy, change in (
        (TOOL_WRITE_GATE, requested.tools),
        (SKILL_ASSIGNMENT_WRITE_GATE, requested.skills),
        (ARTIFACT_TYPE_ASSIGNMENT_WRITE_GATE, requested.artifact_types),
        (KNOWLEDGE_BASE_ASSIGNMENT_WRITE_GATE, requested.knowledge_bases),
    ):
        if change != type(change)():
            await require_assignment_change(write_policy, agent_id, principal)
    if prompt_block_ids:
        await require_assignment_change(PROMPT_BLOCKS_WRITE_GATE, agent_id, principal)
        await _require_addable_prompt_blocks(db, agent_id, principal, prompt_block_ids, unsaved_block_names)
    for knowledge_base_id in [*requested.knowledge_bases.add, *requested.knowledge_bases.remove]:
        await get_authorized_kb_from_database(knowledge_base_id, principal, request=None, write=True)
    try:
        await _require_assignable(db, requested, principal)
        changes = await _saved_then_rolled_back(db, agent_id, requested) if changes_resources else {}
        removes_tools = AssignmentChange(removed=sorted(requested.tools.remove))
        if (
            not prompt_block_ids
            and changes == {"agent_tools": removes_tools}
            and requested == ResourceChanges(tools=ResourceChange(remove=requested.tools.remove))
        ):
            return RecordedSetup(requested=requested, proposed=None, fingerprint=None)
        proposed = ProposedSetup(
            agent_id=agent_id,
            changes=changes,
            unsaved_skills=requested.skills.unsaved,
            prompt_block_ids=prompt_block_ids,
        )
        with proposed_setup_scope(proposed):
            catalog = await runtime_resource_catalog(db=db, agent_id=agent_id)
            unavailable = {*requested.skills.add} - {skill.id for skill in catalog.skills}
            unavailable |= {*requested.artifact_types.add} - {artifact.id for artifact in catalog.artifacts}
            if unavailable:
                raise ValueError(f"Added skills or artifact types cannot run on this agent: {sorted(unavailable)}")
            fingerprint = (await capture_configuration(agent_id, principal.user_id)).fingerprint
    except (ValueError, PrivateToolAssignmentError) as exc:
        raise ApiError(422, ErrorCode.EVAL_CANDIDATE_SETTINGS_INVALID, f"{location}: {exc}") from exc
    return RecordedSetup(requested=requested, proposed=proposed, fingerprint=fingerprint)


def attempt_setup(attempt: Any, preview: SkillPreviewRun | None) -> ProposedSetup | None:
    """The setup one attempt runs its agent with: a skill preview's drafted skill, or its candidate's recorded one."""
    if preview is not None and attempt.candidate_position == 1:
        return preview.source.proposed_setup()
    setup = recorded_setup(attempt.request_overrides)
    return setup.proposed if setup is not None else None


async def require_unchanged_setup(request_overrides: JsonObject | None, owner_user_id: str) -> None:
    """Refuse a turn when anything the candidate runs with changed since its run was created.

    The setup was fingerprinted with the prompt settings of the run's owner, who launched it.
    """
    setup = recorded_setup(request_overrides)
    if setup is None or setup.proposed is None:
        return
    with proposed_setup_scope(setup.proposed):
        current = await capture_configuration(setup.proposed.agent_id, owner_user_id)
    if current.fingerprint != setup.fingerprint:
        raise EvaluationConfigurationConflict(
            "A tool, skill, artifact type, knowledge base or prompt block this candidate runs with changed after the "
            "run was created; start a new comparison"
        )


def require_saveable_candidate(request_overrides: JsonObject | None) -> None:
    """Only the candidate's own run knows its setup: nothing that saves or rebuilds a candidate carries it over."""
    setup = recorded_setup(request_overrides)
    if setup is not None and setup.proposed is not None:
        raise ApiError(
            409,
            ErrorCode.EVAL_CANDIDATE_SETUP_NOT_SAVEABLE,
            "This candidate adds tools, changes the agent's skills, artifact types or knowledge bases, or adds a "
            "saved prompt block. It can be compared, but not applied, adopted or improved in Agent Lab; make those "
            "changes on the agent itself",
        )


async def added_tool_effects(
    agent_id: str, candidate_request_overrides: Sequence[dict[str, Any] | None]
) -> AddedToolEffects:
    """The preflight's names of the tools the candidates add that have effects or whose effects nobody declared."""
    proposed = {
        str(row["tool_id"])
        for request_overrides in candidate_request_overrides
        if (setup := recorded_setup(request_overrides)) is not None
        and setup.proposed is not None
        and "agent_tools" in setup.proposed.changes
        for row in setup.proposed.changes["agent_tools"].rows
    }
    if not proposed:
        return {"added_tools_with_effects": [], "added_tools_with_undeclared_effects": []}
    saved = (await get_active_agent_tool_assignments(await get_database(), [agent_id]))[agent_id].tool_ids
    declared, undeclared = [], []
    for tool in await ToolService.list_tools_by_ids(sorted(proposed.difference(saved))):
        registered = tool_registry.get_tool(tool.name)
        if registered is None or registered.side_effects == "unclassified":
            undeclared.append(tool.name)
        elif registered.side_effects != "none":
            declared.append(tool.name)
    return {
        "added_tools_with_effects": sorted(declared),
        "added_tools_with_undeclared_effects": sorted(undeclared),
    }


async def _require_addable_prompt_blocks(
    db: Any, agent_id: str, principal: AuthenticatedPrincipal, added: list[str], unsaved_names: Sequence[str]
) -> None:
    """Each added saved block must be available to the agent and not already in its prompt or replaced by name."""
    prompt_config = await (await get_prompt_config_service()).get_effective_prompt_config(
        agent_id=agent_id, user_id=principal.user_id
    )
    if prompt_config is None:
        raise ApiError(
            422, ErrorCode.PROMPT_COMPOSITION_INVALID, "The agent has no prompt composition to add saved blocks to"
        )
    agent = await db.get_agent(agent_id)
    catalog = await load_agent_prompt_block_catalog(agent.name, owner_agent_id=agent_id, role=ExecutionType.AGENT)
    if unavailable := sorted(set(added) - {block.id for block in catalog if block.available}):
        raise ApiError(
            422,
            ErrorCode.PROMPT_COMPOSITION_INVALID,
            f"Cannot add prompt blocks that are unavailable to the agent: {unavailable}",
        )
    if conflicting := sorted(set(added) & {*prompt_config["block_ids"], *unsaved_names}):
        raise ApiError(
            422,
            ErrorCode.PROMPT_COMPOSITION_INVALID,
            f"Cannot add prompt blocks the agent already has: {conflicting}",
        )


async def _require_assignable(db: Any, requested: ResourceChanges, principal: AuthenticatedPrincipal) -> None:
    """Each added item must be one the launcher can read and a new agent could be given."""
    await validate_tool_ids(db, requested.tools.add)
    await validate_knowledge_base_ids(db, requested.knowledge_bases.add)
    hidden: list[str] = []
    async with session_scope(db, None) as session:
        try:
            await require_agent_resource_visibility(
                session, principal, tool_ids=requested.tools.add, knowledge_base_ids=[]
            )
        except AgentResourceNotVisible as exc:
            hidden += exc.tool_ids
        kinds: list[tuple[CatalogKind, Any, list[str]]] = [
            ("skill", SkillModel, requested.skills.add),
            ("artifact_type", ArtifactModel, requested.artifact_types.add),
        ]
        for kind, model, ids in kinds:
            if not ids:
                continue
            found = await session.scalars(
                sa.select(sa.cast(model.id, sa.Text)).where(
                    sa.cast(model.id, sa.Text).in_(ids), model.live(), model.available.is_(True)
                )
            )
            owners = await catalog_owners(session, kind, list(found))
            hidden += [i for i in ids if i not in owners or not can_read_catalog_owner(owners[i], principal)]
    if hidden:
        raise ValueError(f"Tools, skills or artifact types not found or unavailable: {hidden}")
    if requested.knowledge_bases.add:
        authorize = await knowledge_base_assignment_authorizer(None, principal)
        manageable = (await authorize(requested.knowledge_bases.add, None)).manageable_ids
        if denied := sorted(set(requested.knowledge_bases.add) - manageable):
            raise ValueError(f"Knowledge bases not found or not assignable: {denied}")


async def _saved_then_rolled_back(db: Any, agent_id: str, requested: ResourceChanges) -> dict[str, AssignmentChange]:
    """Each assignment table's difference between the saved agent and the agent with the changes saved."""
    async with session_scope(db, None) as session:
        save = await session.begin_nested()
        try:
            before = {table: await _live_rows(session, table, agent_id) for table in ASSIGNMENT_COLUMNS}
            await _save_changes(db, session, agent_id, requested, before)
            after = {table: await _live_rows(session, table, agent_id) for table in ASSIGNMENT_COLUMNS}
        finally:
            await save.rollback()
    unsaved_ids = {unsaved_skill_id(agent_id, skill) for skill in requested.skills.unsaved}
    changes = {}
    for table, saved in before.items():
        change = AssignmentChange(
            rows=[row for key, row in after[table].items() if row != saved.get(key) and key not in unsaved_ids],
            removed=sorted(saved.keys() - after[table].keys()),
        )
        if change.rows or change.removed:
            changes[table] = change
    return changes


async def _live_rows(session: AsyncSession, table: str, agent_id: str) -> dict[str, JsonObject]:
    """The agent's live assignments of live resources, by resource id."""
    column = ASSIGNMENT_COLUMNS[table]
    live_skill = "AND EXISTS (SELECT 1 FROM skills s WHERE s.id = a.skill_id AND s.archived_at IS NULL)"
    rows = await session.execute(
        sa.text(
            f"SELECT a.{column}::text, to_jsonb(a) - ARRAY['agent_id', 'created_at', 'updated_at'] FROM {table} a "  # noqa: S608  # QRY-5[fixed-identifier]: table and column come from ASSIGNMENT_COLUMNS
            f"WHERE a.agent_id = :agent_id AND a.archived_at IS NULL {live_skill if table == 'agent_skills' else ''} "
            f"ORDER BY a.{column}"
        ),
        {"agent_id": agent_id},
    )
    return dict(rows.tuples().all())


async def _save_changes(
    db: Any,
    session: AsyncSession,
    agent_id: str,
    requested: ResourceChanges,
    before: dict[str, dict[str, JsonObject]],
) -> None:
    """Remove then add through the services an admin's save uses, tools last so required ones are already known."""

    async def attach(resource_type: Any, resource_ids: list[str]) -> None:
        for resource_id in resource_ids:
            await attach_agent_resource_with_required_tools(
                db, agent_id, resource_type=resource_type, resource_id=resource_id, session=session
            )

    async def detach(label: str, table: str, change: ResourceChange, unassign: Callable[..., Awaitable[Any]]) -> None:
        if missing := sorted(set(change.remove) - before[table].keys()):
            raise ValueError(f"Cannot remove {label} the agent does not have: {missing}")
        for resource_id in change.remove:
            await unassign(agent_id, resource_id, session=session)

    for label, table, change in (
        ("skills", "agent_skills", requested.skills),
        ("artifact types", "agent_artifacts", requested.artifact_types),
        ("knowledge bases", "agent_knowledge_bases", requested.knowledge_bases),
        ("tools", "agent_tools", requested.tools),
    ):
        if assigned := sorted(before[table].keys() & set(change.add)):
            raise ValueError(f"Cannot add {label} the agent already has: {assigned}")
    await detach("skills", "agent_skills", requested.skills, db.unassign_skill)
    for skill in requested.skills.unsaved:
        await _save_skill(session, agent_id, skill)
    await attach("skill", [*requested.skills.add, *(unsaved_skill_id(agent_id, s) for s in requested.skills.unsaved)])
    await detach("artifact types", "agent_artifacts", requested.artifact_types, db.unassign_artifact)
    await attach("artifact", requested.artifact_types.add)
    await detach("knowledge bases", "agent_knowledge_bases", requested.knowledge_bases, db.unassign_knowledge_base)
    await attach("knowledge_base", requested.knowledge_bases.add)
    for tool_id in requested.tools.add:
        await db.assign_tool_to_agent(agent_id, tool_id, session=session)
    await detach("tools", "agent_tools", requested.tools, db.unassign_tool_from_agent)


async def _save_skill(session: AsyncSession, agent_id: str, skill: SkillDraftContent) -> None:
    """Store an unsaved skill in place of its namesake, so whatever requires that name gets this one."""
    namesake = SkillModel.name == skill.name, SkillModel.live()
    if await session.scalar(sa.select(SkillModel.is_system_skill).where(*namesake)):
        raise ValueError(f"An unsaved skill cannot replace the code-managed skill '{skill.name}'")
    await session.execute(sa.update(SkillModel).where(*namesake).values(archived_at=sa.func.now()))
    await session.execute(
        sa.insert(SkillModel).values(
            id=uuid.UUID(unsaved_skill_id(agent_id, skill)), **skill.model_dump(mode="json", exclude={"files"})
        )
    )
