"""Resolve an approved Agent Lab draft's resource changes into the setup its lane runs with."""

from __future__ import annotations

from typing import Any

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.candidate_config import resolve_candidate_overrides, resolve_setup
from agentflow_core.catalog.evaluation_config_integrity import capture_configuration
from agentflow_core.database.proposed_assignments import proposed_setup_scope
from agentflow_core.error_codes import ErrorCode
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.models.candidate_config_overrides import CandidateConfigOverrides, RecordedSetup
from agentflow_core.utils.invariants import present


async def resolve_draft(
    config: CandidateConfigOverrides,
    *,
    db: Any,
    agent_id: str,
    principal: AuthenticatedPrincipal,
    tested_user_id: str,
    runtime_defaults: dict[str, Any] | None,
    base: RecordedSetup | None,
) -> tuple[CandidateConfigOverrides, RecordedSetup | None]:
    """The draft's validated configuration and, when it changes the agent's rows, the setup its lane runs with.

    A draft resolves in one order. ``base``, the evaluated candidate's setup a Lab session improving it starts from,
    applies first; the draft's ``resource_changes`` are made after it; ``selected_tools``, ``skills`` and
    ``artifacts`` then choose among the resources of the agent with those changes saved. A selection must keep every
    tool, saved skill and artifact type the changes add and nothing they remove; the changes' unsaved skills always
    run beside the selected skills. Contradictory input is refused with 422 ``agent_lab_draft_config_conflict``.

    ``principal`` approves the draft and must be allowed every save its resource changes stand for; the setup is
    fingerprinted as ``tested_user_id``, the session owner, sees the agent, as the lane rechecks it. Changes that only
    remove tools run as the remaining tool selection.
    """
    requested = config.resource_changes
    if base is not None:
        try:
            requested = base.requested if requested is None else base.requested.followed_by(requested)
        except ValueError as exc:
            raise ApiError(422, ErrorCode.AGENT_LAB_DRAFT_CONFIG_CONFLICT, str(exc)) from exc
    if requested is None:
        resolved = await resolve_candidate_overrides(
            config,
            db=db,
            agent_id=agent_id,
            tenant_id=principal.tenant_name,
            principal=principal,
            runtime_defaults=runtime_defaults,
        )
        return resolved, None
    contradictions = [
        f"{field} {sorted(conflict)}"
        for field, selection, change in (
            ("selected_tools", config.selected_tools, requested.tools),
            ("skills", config.skills, requested.skills),
            ("artifacts", config.artifacts, requested.artifact_types),
        )
        if selection is not None and (conflict := ({*change.add} - {*selection}) | ({*change.remove} & {*selection}))
    ]
    if contradictions:
        raise ApiError(
            422,
            ErrorCode.AGENT_LAB_DRAFT_CONFIG_CONFLICT,
            "A selection must keep what the draft's resource changes add and leave out what they remove: "
            + "; ".join(contradictions),
        )
    setup, remaining_tools = await resolve_setup(
        db,
        agent_id,
        principal,
        "effective_config.resource_changes",
        requested,
        [] if base is None else present(base.proposed, "a session's base setup proposes rows").prompt_block_ids,
        [block.name for block in config.prompt_blocks or []],
    )
    if setup is None:
        raise ApiError(
            422, ErrorCode.AGENT_LAB_RECOMMENDATION_CONFIG_INVALID, "effective_config.resource_changes changes nothing"
        )
    if setup.proposed is not None:
        with proposed_setup_scope(setup.proposed):
            owner_view = await capture_configuration(agent_id, tested_user_id)
        setup = setup.model_copy(update={"fingerprint": owner_view.fingerprint})
    selected_tools = config.selected_tools if config.selected_tools is not None else remaining_tools
    skills = config.skills
    if skills is not None and setup.proposed is not None:
        skills = [*skills, *setup.proposed.skills]
    with proposed_setup_scope(setup.proposed):
        resolved = await resolve_candidate_overrides(
            config.model_copy(update={"selected_tools": selected_tools, "skills": skills}),
            db=db,
            agent_id=agent_id,
            tenant_id=principal.tenant_name,
            principal=principal,
            runtime_defaults=runtime_defaults,
        )
    return resolved, setup if setup.proposed is not None else None
