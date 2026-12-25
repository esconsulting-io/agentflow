"""Saving a reviewed Agent Lab or evaluation configuration as a new agent or onto its source agent."""

from __future__ import annotations

from typing import Any

from agentflow_core.agent_configuration_errors import AgentConfigurationConflict, AgentConfigurationTargetMissing
from agentflow_core.agent_lab.agent_lab_resource_reads import (
    get_agent_lab_resource_options,
)
from agentflow_core.agent_tool_requirements import RequiredToolError
from agentflow_core.agents.agent_lab_source_changes import (
    PreparedChanges,
    SourceChangeConflict,
    apply_source_change,
    load_source_change_evidence,
)
from agentflow_core.agents.configuration_service import (
    CREATED_AGENT_PROMPT_ROLE,
    AgentConfigurationService,
    InvalidPromptCompositionError,
)
from agentflow_core.app.agent_lab.agent_lab_promotions import retain_promotion_evidence
from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.candidate_config import resolve_candidate_overrides
from agentflow_core.app.candidate_setup import ResolvedSetup
from agentflow_core.app.endpoints.agent_lab_models import (
    AgentLabPromotedAgent,
)
from agentflow_core.app.endpoints.agent_lab_promotion_receipts import promotion_receipt_fields
from agentflow_core.app.endpoints.shared import (
    AgentRuntimeOverrides,
)
from agentflow_core.catalog.agent_catalog_access import AgentCatalogAccessDenied
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.catalog.agent_resource_tool_requirements import InvalidToolAssignmentsError
from agentflow_core.catalog.agent_tool_assignment_service import (
    get_active_agent_tool_assignments,
)
from agentflow_core.catalog.evaluation_config_integrity import (
    EvaluationConfigurationConflict,
    require_configuration_fingerprint,
)
from agentflow_core.database.agent_assignment_store import AgentAssignmentStore
from agentflow_core.database.connection import get_database
from agentflow_core.error_codes import ErrorCode
from agentflow_core.evals.agent_lab_source_change import (
    AgentLabSourceApplyIntent,
    AgentLabSourceChangeReceipt,
    RetainedSourceSettings,
)
from agentflow_core.evals.evaluation_lab import (
    AgentLabPromotionEvidence,
    source_change_validation,
)
from agentflow_core.execution_contract import ExecutionType
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.knowledge.knowledge_base_scope_service import runtime_knowledge_base_assignment_authorizer
from agentflow_core.llm.llm_config import (
    LLM_CONFIG_KEYS,
    merge_inherited_llm_config,
)
from agentflow_core.memory_policy import MemoryPolicy
from agentflow_core.models.agent_models import AgentConfig
from agentflow_core.models.candidate_config_overrides import CandidateConfigOverrides
from agentflow_core.prompts.catalog import append_prompt_block_ids, build_prompt_block_catalog
from agentflow_core.prompts.prompt_config_service import get_prompt_config_service
from agentflow_core.utils.invariants import present
from agentflow_core.utils.json_types import JsonObject
from agentflow_core.utils.prompt_errors import PromptBlockContractError


def require_persistable_agent_overrides(overrides: dict[str, Any]) -> None:
    """Reject per-call settings that canonical agent creation cannot preserve."""
    persistent_fields = (set(AgentRuntimeOverrides.model_fields) - {"reasoning_summary"}) | {
        "selected_tools",
        "skills",
        "artifacts",
        "prompt_blocks",
        "prompt_block_removals",
        "max_turns",
        "voice",
        "style",
        "verbosity",
    }
    unsupported = sorted(set(overrides) - persistent_fields)
    if unsupported:
        raise ApiError(
            409,
            ErrorCode.AGENT_LAB_SETTINGS_NOT_PERSISTABLE,
            "These per-call settings cannot be saved as agent configuration: " + ", ".join(unsupported),
        )


def evaluated_agent_runtime(model: str, reasoning: Any, overrides: dict[str, Any]) -> AgentRuntimeOverrides:
    """The runtime settings an evaluated configuration saves; ``create_improved_agent`` rejects unsaveable ones."""
    return AgentRuntimeOverrides.model_validate(
        {
            "model": model,
            "reasoning": reasoning,
            **{key: value for key, value in overrides.items() if key in AgentRuntimeOverrides.model_fields},
        }
    )


async def _promoted_prompt_blocks(
    source_agent: AgentConfig,
    *,
    source_agent_id: str,
    tested_user_id: str,
    effective_config: CandidateConfigOverrides | None,
    role: ExecutionType,
) -> tuple[list[str] | None, list[dict[str, Any]]]:
    """The prompt blocks the destination selects and the block content it saves, from ``tested_user_id``'s view."""
    prompt_config_service = await get_prompt_config_service()
    source_prompt_config = await prompt_config_service.get_effective_prompt_config(
        agent_id=source_agent_id, user_id=tested_user_id
    )
    block_ids = source_prompt_config.get("block_ids") if isinstance(source_prompt_config, dict) else None
    # A candidate block named like one the source selects replaces that block's content for the destination.
    replaced_ids = set(block_ids or [])
    block_mutations: list[dict[str, Any]] = []
    if effective_config is not None and effective_config.prompt_block_removals:
        if not isinstance(block_ids, list):
            raise ApiError(
                422,
                ErrorCode.AGENT_LAB_SOURCE_PROMPT_CONFIG_UNAVAILABLE,
                "The source agent prompt configuration is unavailable",
            )
        removals = set(effective_config.prompt_block_removals)
        missing_block_ids = sorted(removals - set(block_ids))
        if missing_block_ids:
            raise ApiError(
                422,
                ErrorCode.AGENT_LAB_PROMPT_BLOCK_NOT_FOUND,
                f"Cannot remove unavailable prompt blocks: {missing_block_ids}",
            )
        block_ids = [block_id for block_id in block_ids if block_id not in removals]
    if effective_config is not None and effective_config.prompt_blocks:
        selected_block_ids = list(block_ids or [])
        existing_block_ids = set(selected_block_ids)
        for inline_block in effective_config.prompt_blocks:
            if inline_block.name in existing_block_ids:
                raise ApiError(
                    422,
                    ErrorCode.AGENT_LAB_PROMPT_BLOCK_CONFLICT,
                    f"Cannot promote prompt block '{inline_block.name}' because it already exists on the source agent",
                )
            block_mutations.append(
                {
                    "action": "update" if inline_block.name in replaced_ids else "create",
                    "block_id": inline_block.name,
                    "block_type": "static",
                    "body": inline_block.body,
                    "description": inline_block.description or (None if inline_block.name in replaced_ids else ""),
                    "message": inline_block.message,
                    "mode": inline_block.mode,
                    "scope": inline_block.scope,
                    "tags": inline_block.tags,
                    "order": inline_block.order,
                    "ttl": inline_block.ttl,
                    "available": inline_block.enabled,
                }
            )
            existing_block_ids.add(inline_block.name)
            selected_block_ids.append(inline_block.name)
        try:
            _, projected_rows = await prompt_config_service.preview_tenant_prompt_state(
                agent_id=source_agent_id,
                agent_name=source_agent.name,
                role=role,
                block_ids=selected_block_ids,
                block_mutations=block_mutations,
            )
        except PromptBlockContractError as exc:
            raise ApiError(422, ErrorCode.AGENT_LAB_PROMPT_BLOCK_CONFLICT, str(exc)) from exc
        except ValueError as exc:
            raise ApiError(409, ErrorCode.AGENT_LAB_PROMOTION_CONFIG_CONFLICT, str(exc)) from exc
        catalog = build_prompt_block_catalog(
            agent_name=source_agent.name,
            role=role,
            db_prompt_blocks=projected_rows,
        )
        block_ids = append_prompt_block_ids(catalog, block_ids or [], {m["block_id"] for m in block_mutations})
    return block_ids, block_mutations


async def _fork_agent(
    source_agent: AgentConfig,
    *,
    source_agent_id: str,
    name: str,
    description: str,
    current_user: AuthenticatedPrincipal,
    tested_user_id: str,
    tool_ids: list[str],
    skill_ids: list[str],
    artifact_ids: list[str],
    llm_config: JsonObject,
    effective_runtime: JsonObject,
    block_ids: list[str] | None,
    block_mutations: list[dict[str, Any]],
    memory_policy: MemoryPolicy,
    creation_metadata: JsonObject,
    promotion_evidence: AgentLabPromotionEvidence | None,
    source_config_fingerprint: str,
    recorded_definition: JsonObject | None,
    setup_changes: PreparedChanges | None,
) -> AgentLabPromotedAgent:
    """Create the promoted agent as a clone of the unchanged source, with the source's knowledge bases.

    ``setup_changes`` are then saved on the clone in its creation transaction. ``promotion_evidence`` is retained
    only after every precondition passes, and recorded as the agent's origin.
    """
    kb_ids = (
        list(source_agent.knowledge_bases)
        if source_agent.knowledge_bases is not None
        else await AgentAssignmentStore(await get_database()).get_knowledge_bases(source_agent_id)
    )
    assignment_authorizer = await runtime_knowledge_base_assignment_authorizer()
    if kb_ids:
        assignment_authorization = await assignment_authorizer(kb_ids, None)
        unassignable = sorted(set(kb_ids) - set(assignment_authorization.manageable_ids))
        if unassignable:
            raise ApiError(
                409,
                ErrorCode.KNOWLEDGE_BASE_NOT_ASSIGNABLE,
                f"Cannot promote with unassignable knowledge bases: {', '.join(unassignable)}",
            )
    if promotion_evidence is not None:
        creation_metadata = {
            **creation_metadata,
            "agent_lab_origin": await retain_promotion_evidence(promotion_evidence),
        }
    try:
        created = await AgentConfigurationService.create_agent(
            user_id=current_user.user_id,
            audit_principal=current_user,
            name=name,
            description=description,
            tool_ids=tool_ids,
            kb_ids=kb_ids,
            skill_ids=skill_ids,
            artifact_ids=artifact_ids,
            # The clone path copies the source's guardrail instances with their settings.
            guardrail_ids=[],
            llm_config=llm_config,
            memory_policy=memory_policy,
            kb_retrieval_options=source_agent.kb_retrieval_options,
            **(
                {
                    key: effective_runtime[key]
                    for key in ("max_turns", "voice", "style", "verbosity")
                    if key in effective_runtime
                }
            ),
            parent_ids=[],
            block_ids=block_ids,
            block_mutations=block_mutations or None,
            creation_metadata=creation_metadata,
            authorize_kb_assignment=assignment_authorizer,
            clone_source_agent_id=source_agent_id,
            clone_source_config_fingerprint=source_config_fingerprint,
            clone_source_user_id=tested_user_id,
            clone_source_definition=recorded_definition,
            clone_resource_changes=setup_changes,
            record_initial_configuration=True,
        )
    except AgentCatalogAccessDenied as exc:
        raise ApiError(403, ErrorCode.AGENT_LAB_PROMOTION_FORBIDDEN, str(exc)) from exc
    except (
        AgentConfigurationConflict,
        AgentConfigurationTargetMissing,
        EvaluationConfigurationConflict,
        InvalidPromptCompositionError,
        InvalidToolAssignmentsError,
        RequiredToolError,
    ) as exc:
        raise ApiError(409, ErrorCode.AGENT_LAB_PROMOTION_CONFIG_CONFLICT, str(exc)) from exc
    return AgentLabPromotedAgent(
        agent_id=present(created.id, "a stored agent has an ID"),
        name=created.name,
        description=created.description or "",
        **promotion_receipt_fields(present(created.metadata, "a promoted agent records its origin")),
    )


async def create_improved_agent(
    *,
    source_agent_id: str,
    name: str | None,
    description: str | None,
    current_user: AuthenticatedPrincipal,
    tested_user_id: str,
    effective_config: CandidateConfigOverrides | None,
    runtime_overrides: JsonObject,
    tested_runtime: JsonObject | None,
    source_config_fingerprint: str,
    runtime_defaults: JsonObject | None,
    creation_metadata: JsonObject,
    recorded_definition: JsonObject | None = None,
    source_apply: AgentLabSourceApplyIntent | None = None,
    promotion_evidence: AgentLabPromotionEvidence | None = None,
    setup: ResolvedSetup | None = None,
) -> AgentLabPromotedAgent:
    """Materialize a reviewed configuration through the canonical agent creation path.

    ``tested_user_id`` is the user whose view of the source was tested: its prompt composition is read, and the
    source's unchanged ``source_config_fingerprint`` (or ``recorded_definition``) is checked, under that user. A fork
    retains ``promotion_evidence`` immediately before the agent is created and records it as the agent's origin.
    ``setup`` is what the candidate ran adding to and removing from the source, already resolved again for
    ``current_user`` by ``require_promotable_setup``; it is saved with the rest of the configuration in one
    transaction.
    """
    db = await get_database()
    source_agent = await AgentDefinitionStore(db).get_agent(source_agent_id)
    if source_agent is None:
        raise ApiError(404, ErrorCode.AGENT_NOT_FOUND, "The candidate agent no longer exists")
    if recorded_definition is None:
        try:
            await require_configuration_fingerprint(source_agent_id, tested_user_id, source_config_fingerprint)
        except EvaluationConfigurationConflict as exc:
            raise ApiError(409, ErrorCode.AGENT_LAB_PROMOTION_CONFIG_CONFLICT, str(exc)) from exc
    setup_changes = None if setup is None else setup.prepared
    if effective_config is not None and setup is not None:
        # The selections chose among the agent with the setup saved; the save selects among the agent's own rows,
        # keeping what the setup removes, and then makes the setup's changes.
        changes = setup.recorded.requested
        run_only = {*present(setup.recorded.proposed, "a promotable setup proposes rows").skills}
        effective_config = effective_config.model_copy(
            update={
                field: None
                if selection is None
                else [*(i for i in selection if i not in {*change.add, *run_only}), *change.remove]
                for field, selection, change in (
                    ("selected_tools", effective_config.selected_tools, changes.tools),
                    ("skills", effective_config.skills, changes.skills),
                    ("artifacts", effective_config.artifacts, changes.artifact_types),
                )
            }
        )
    if effective_config is not None:
        effective_config = await resolve_candidate_overrides(
            effective_config,
            db=db,
            agent_id=source_agent_id,
            tenant_id=current_user.tenant_name,
            principal=current_user,
            runtime_defaults=runtime_defaults,
        )
    assignments = await get_active_agent_tool_assignments(db, [source_agent_id])
    if effective_config is not None and effective_config.selected_tools is not None:
        tool_ids = list(effective_config.selected_tools)
    else:
        tool_ids = list(assignments[source_agent_id].tool_ids) if source_agent_id in assignments else []
    effective_runtime = runtime_overrides
    if effective_config is not None:
        effective_runtime = {**effective_runtime, **effective_config.runtime_values()}
    if tested_runtime is not None:
        effective_runtime = tested_runtime
    require_persistable_agent_overrides(effective_runtime)
    prompt_role = ExecutionType(source_apply.role) if source_apply is not None else CREATED_AGENT_PROMPT_ROLE
    block_ids, block_mutations = await _promoted_prompt_blocks(
        source_agent,
        source_agent_id=source_agent_id,
        tested_user_id=tested_user_id,
        effective_config=effective_config,
        role=prompt_role,
    )
    added_block_ids = (
        [] if setup is None else present(setup.recorded.proposed, "a promotable setup proposes rows").prompt_block_ids
    )
    if added_block_ids:
        if block_ids is None:
            raise ApiError(
                422,
                ErrorCode.AGENT_LAB_SOURCE_PROMPT_CONFIG_UNAVAILABLE,
                "The source agent prompt configuration is unavailable",
            )
        block_ids = [*block_ids, *added_block_ids]
    if setup is not None:
        creation_metadata = {
            **creation_metadata,
            "candidate_setup": {
                "fingerprint": setup.recorded.fingerprint,
                "changes": setup.recorded.requested.model_dump(mode="json", exclude_defaults=True),
            },
        }
    skill_ids = (
        list(effective_config.skills) if effective_config is not None and effective_config.skills is not None else None
    )
    artifact_ids = (
        list(effective_config.artifacts)
        if effective_config is not None and effective_config.artifacts is not None
        else None
    )
    if skill_ids is None or artifact_ids is None:
        inherited = await get_agent_lab_resource_options(db, source_agent_id, include_body=False)
        if skill_ids is None:
            skill_ids = [resource["id"] for resource in inherited.skills]
        if artifact_ids is None:
            artifact_ids = [resource["id"] for resource in inherited.artifacts]
    llm_config = merge_inherited_llm_config(
        source_agent.llm_config,
        {key: value for key, value in effective_runtime.items() if key in LLM_CONFIG_KEYS},
    )
    memory_policy = effective_runtime.get("memory_policy", source_agent.memory_policy)
    if source_apply is not None:
        try:
            receipt = await apply_source_change(
                agent_id=source_agent_id,
                expected_revision=source_apply.expected_revision,
                request_id=source_apply.request_id,
                request_sha256=source_apply.request_sha256,
                settings=RetainedSourceSettings(
                    llm_config=llm_config,
                    memory_policy=memory_policy,
                    **{
                        key: effective_runtime.get(key, getattr(source_agent, key))
                        for key in ("max_turns", "voice", "style", "verbosity")
                    },
                ),
                block_ids=block_ids,
                block_mutations=block_mutations,
                source_fingerprint=source_config_fingerprint,
                recorded_definition=recorded_definition,
                evidence=source_apply.evidence,
                selected_tools=effective_config.selected_tools if effective_config is not None else None,
                skills=effective_config.skills if effective_config is not None else None,
                artifacts=effective_config.artifacts if effective_config is not None else None,
                setup_changes=setup_changes,
                principal=current_user,
                tested_user_id=tested_user_id,
                role=prompt_role,
            )
        except PermissionError as exc:
            raise ApiError(403, ErrorCode.AGENT_LAB_PROMOTION_FORBIDDEN, str(exc)) from exc
        except (SourceChangeConflict, EvaluationConfigurationConflict, ValueError) as exc:
            raise ApiError(409, ErrorCode.AGENT_LAB_SOURCE_CHANGE_CONFLICT, str(exc)) from exc
        return await source_change_result(receipt, current_user)
    if name is None:
        raise ApiError(422, ErrorCode.AGENT_LAB_FORK_NAME_REQUIRED, "Fork promotion requires an agent name")
    return await _fork_agent(
        source_agent,
        source_agent_id=source_agent_id,
        name=name,
        description=(source_agent.description or "") if description is None else description,
        current_user=current_user,
        tested_user_id=tested_user_id,
        tool_ids=tool_ids,
        skill_ids=skill_ids,
        artifact_ids=artifact_ids,
        llm_config=llm_config,
        effective_runtime=effective_runtime,
        block_ids=block_ids,
        block_mutations=block_mutations,
        memory_policy=memory_policy,
        creation_metadata=creation_metadata,
        promotion_evidence=promotion_evidence,
        source_config_fingerprint=source_config_fingerprint,
        recorded_definition=recorded_definition,
        setup_changes=setup_changes,
    )


async def source_change_result(
    receipt: AgentLabSourceChangeReceipt, principal: AuthenticatedPrincipal
) -> AgentLabPromotedAgent:
    db = await get_database()
    agent = await AgentDefinitionStore(db).get_agent(receipt.agent_id)
    evidence = await load_source_change_evidence(receipt.agent_id, receipt.id, principal)
    if agent is None or evidence is None:
        raise ApiError(404, ErrorCode.AGENT_NOT_FOUND, "Applied source agent not found")
    return AgentLabPromotedAgent(
        agent_id=present(agent.id, "a stored agent has an ID"),
        name=agent.name,
        description=agent.description or "",
        source_change=receipt,
        initial_configuration_fingerprint=receipt.after_fingerprint,
        **source_change_validation(evidence),
    )
