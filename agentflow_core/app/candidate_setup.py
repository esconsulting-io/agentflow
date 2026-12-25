"""Resolve what a candidate adds to and removes from its agent into the exact setup its run is given.

The changes are saved with the assignment services and always rolled back, so the launcher gets the checks, required
tools and refusals of a real save, and the run gets the rows that save would have left.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal, TypedDict

import sqlalchemy as sa

from agentflow_core.agents.agent_lab_source_changes import PreparedChanges, prepare_changes, saved_then_rolled_back
from agentflow_core.agents.configuration_service import validate_tool_ids
from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.endpoints.agent_assignment_routes import require_assignment_change
from agentflow_core.app.endpoints.artifact_types import ARTIFACT_TYPE_ASSIGNMENT_WRITE_GATE
from agentflow_core.app.endpoints.guardrails import GUARDRAIL_ASSIGNMENT_WRITE_GATE
from agentflow_core.app.endpoints.knowledge_bases.authorization import (
    get_authorized_kb_from_database,
    knowledge_base_assignment_authorizer,
)
from agentflow_core.app.endpoints.knowledge_bases_catalog import KNOWLEDGE_BASE_ASSIGNMENT_WRITE_GATE
from agentflow_core.app.endpoints.prompts import PROMPT_BLOCKS_WRITE_GATE
from agentflow_core.app.endpoints.skills import SKILL_ASSIGNMENT_WRITE_GATE, SKILL_WRITE_GATE
from agentflow_core.app.endpoints.tools import TOOL_WRITE_GATE
from agentflow_core.catalog.agent_catalog_access import AgentResourceNotVisible, require_agent_resource_visibility
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.catalog.agent_resource_tool_requirements import PrivateToolAssignmentError
from agentflow_core.catalog.agent_tool_assignment_service import get_active_agent_tool_assignments
from agentflow_core.catalog.evaluation_config_integrity import EvaluationConfigurationConflict, capture_configuration
from agentflow_core.catalog_ownership import CatalogKind, catalog_owners
from agentflow_core.catalog_scope_policy import can_read_catalog_owner
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import ArtifactModel, SkillModel
from agentflow_core.database.proposed_assignments import proposed_setup_scope
from agentflow_core.error_codes import ErrorCode
from agentflow_core.execution_contract import ExecutionType
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.knowledge.knowledge_base_assignments import validate_knowledge_base_ids
from agentflow_core.models.candidate_config_overrides import (
    CandidateConfigOverrides,
    RecordedSetup,
    ResourceChange,
    ResourceChanges,
    recorded_setup,
)
from agentflow_core.models.proposed_setup import AssignmentChange, ProposedSetup
from agentflow_core.models.skill_preview import SkillPreviewRun
from agentflow_core.prompts.catalog_projection import load_agent_prompt_block_catalog
from agentflow_core.prompts.prompt_config_service import get_prompt_config_service
from agentflow_core.runtime_resources.composition import runtime_resource_catalog
from agentflow_core.tools.registry import tool_registry
from agentflow_core.tools.tool_service import ToolService
from agentflow_core.utils.db_session import session_scope
from agentflow_core.utils.invariants import present
from agentflow_core.utils.json_types import JsonObject


class AddedToolEffects(TypedDict):
    added_tools_with_effects: list[str]
    added_tools_with_undeclared_effects: list[str]


# Where a candidate's setup is saved: onto the agent it ran on, or onto a new clone of that agent.
SavedOn = Literal["source", "clone"]


@dataclass(frozen=True)
class ResolvedSetup:
    """The setup a candidate's changes resolve to, and the changes prepared for the save that stores it."""

    recorded: RecordedSetup
    prepared: PreparedChanges


async def resolve_candidate_setup(
    requested: ResourceChanges,
    prompt_block_ids: list[str],
    unsaved_block_names: Sequence[str],
    *,
    db: Any,
    agent_id: str,
    principal: AuthenticatedPrincipal,
    location: str,
    saved_on: SavedOn,
) -> ResolvedSetup | None:
    """The setup a run of ``agent_id`` gets from these changes and the saved prompt blocks ``prompt_block_ids`` it
    composes after the agent's own and its unsaved blocks ``unsaved_block_names``; ``None`` when they change nothing.

    ``principal`` is the execution principal, which carries the owner scope the request selected and verified, and
    must be allowed every save the changes stand for, as the assignment routes check it. Changes ``saved_on`` the
    ``"source"`` require the right to change ``agent_id``. Changes saved on a ``"clone"`` of it, which ``principal``
    creates and owns, require only the assignment routes' role gates and that ``principal`` may read and assign
    every added resource; the clone starts as a copy of ``agent_id``, so the rows are resolved on ``agent_id``.
    """
    changes_resources = requested != ResourceChanges()
    if not changes_resources and not prompt_block_ids:
        return None
    for write_policy, change in (
        (TOOL_WRITE_GATE, requested.tools),
        (SKILL_ASSIGNMENT_WRITE_GATE, requested.skills),
        (ARTIFACT_TYPE_ASSIGNMENT_WRITE_GATE, requested.artifact_types),
        (KNOWLEDGE_BASE_ASSIGNMENT_WRITE_GATE, requested.knowledge_bases),
        (GUARDRAIL_ASSIGNMENT_WRITE_GATE, requested.guardrails),
    ):
        if change != type(change)():
            await _require_change(write_policy, agent_id, principal, saved_on)
    if prompt_block_ids:
        await _require_change(PROMPT_BLOCKS_WRITE_GATE, agent_id, principal, saved_on)
        await _require_addable_prompt_blocks(db, agent_id, principal, prompt_block_ids, unsaved_block_names)
    for knowledge_base_id in [*requested.knowledge_bases.add, *requested.knowledge_bases.remove]:
        await get_authorized_kb_from_database(knowledge_base_id, principal, request=None, write=True)
    try:
        await _require_assignable(db, requested, principal)
        prepared = await prepare_changes(agent_id, requested)
        changes = (
            await saved_then_rolled_back(db, agent_id, prepared, updated_by=principal.user_id)
            if changes_resources
            else {}
        )
        removes_tools = AssignmentChange(removed=sorted(requested.tools.remove))
        if (
            not prompt_block_ids
            and changes == {"agent_tools": removes_tools}
            and requested == ResourceChanges(tools=ResourceChange(remove=requested.tools.remove))
        ):
            return ResolvedSetup(RecordedSetup(requested=requested, proposed=None, fingerprint=None), prepared)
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
    return ResolvedSetup(RecordedSetup(requested=requested, proposed=proposed, fingerprint=fingerprint), prepared)


async def _require_change(
    write_policy: Any, agent_id: str, principal: AuthenticatedPrincipal, saved_on: SavedOn
) -> None:
    if saved_on == "source":
        await require_assignment_change(write_policy, agent_id, principal)
    else:
        await write_policy.dependency(principal)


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
            "A tool, skill, artifact type, knowledge base, guardrail or prompt block this candidate runs with changed "
            "after the run was created; start a new comparison"
        )


async def require_current_setup(
    setup: RecordedSetup | None,
    config: CandidateConfigOverrides | None,
    *,
    agent_id: str,
    principal: AuthenticatedPrincipal,
    location: str,
    saved_on: SavedOn,
) -> ResolvedSetup | None:
    """A candidate's recorded setup resolved again, as ``principal``, after the unsaved prompt blocks of its resource
    ``config``, with the checks of a save ``saved_on`` the source or a new clone of it (see
    ``resolve_candidate_setup``); ``None`` when the candidate changed no rows.

    A setup the changes no longer resolve to is refused with 409.
    """
    if setup is None or setup.proposed is None:
        return None
    current = await resolve_candidate_setup(
        setup.requested,
        setup.proposed.prompt_block_ids,
        [block.name for block in (config.prompt_blocks if config is not None else None) or []],
        db=await get_database(),
        agent_id=agent_id,
        principal=principal,
        location=location,
        saved_on=saved_on,
    )
    if current is None or current.recorded.proposed != setup.proposed:
        raise ApiError(
            409,
            ErrorCode.AGENT_LAB_PROMOTION_CONFIG_CONFLICT,
            "A tool, skill, artifact type, knowledge base, guardrail or prompt block this candidate changes is "
            "different now; compare again before saving it",
        )
    return current


async def require_promotable_setup(
    setup: RecordedSetup | None,
    config: CandidateConfigOverrides | None,
    *,
    agent_id: str,
    principal: AuthenticatedPrincipal,
    location: str,
    saved_on: SavedOn,
) -> ResolvedSetup | None:
    """The setup a save of the candidate stores, as it was recorded, when it still resolves for ``principal`` to what
    ran (see ``require_current_setup``).

    The save creates the setup's unsaved skills as ``principal``'s skills, which takes the skill creation permission;
    it is refused with 409 while a skill holds the name of one of them.
    """
    if setup is not None and setup.proposed is not None and (names := [s.name for s in setup.requested.skills.unsaved]):
        await SKILL_WRITE_GATE.dependency(principal)
        async with session_scope(await get_database(), None) as session:
            taken = sorted(
                await session.scalars(sa.select(SkillModel.name).where(SkillModel.name.in_(names), SkillModel.live()))
            )
        if taken:
            raise ApiError(
                409,
                ErrorCode.EVAL_CANDIDATE_SETUP_NOT_SAVEABLE,
                f"Skills named {taken} already exist, so this candidate's skills of those names cannot be saved. "
                "Rename them and compare again",
            )
    current = await require_current_setup(
        setup,
        config,
        agent_id=agent_id,
        principal=principal,
        location=location,
        saved_on=saved_on,
    )
    return None if current is None else ResolvedSetup(present(setup, "a resolved setup was recorded"), current.prepared)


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
    agent = present(await AgentDefinitionStore(db).get_agent(agent_id), "the prompt composition belongs to an agent")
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
