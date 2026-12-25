"""Resolve candidate configuration overrides against their agent and convert them to dispatched request settings.

Agent Lab drafts and evaluation-run candidates share this one resolution and conversion path, so a configuration
is validated, evaluated, adopted and applied with the same meaning.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import dataclasses
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, JSONPATH

from agentflow_core.agent_lab.agent_lab_resource_reads import get_agent_lab_available_resource_ids
from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.candidate_setup import AddedToolEffects, added_tool_effects, resolve_candidate_setup
from agentflow_core.app.endpoints.eval_request_models import EvaluationRerunRequest
from agentflow_core.app.endpoints.shared import AgentRuntimeOverrides, BaseAgentRequest
from agentflow_core.app.evaluation_tool_behavior import available_mock_tools
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.catalog.agent_tool_assignment_service import get_active_agent_tool_assignments
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import (
    EvaluationCandidateAttempt,
    EvaluationQuestion,
    EvaluationQuestionSet,
    EvaluationQuestionSetItem,
)
from agentflow_core.database.proposed_assignments import proposed_setup_scope
from agentflow_core.error_codes import ErrorCode
from agentflow_core.evals.datasets import EvaluationQuestionInput
from agentflow_core.evals.dispatcher import eval_environment_available_tools, eval_environment_mocked_tools
from agentflow_core.evals.question_sets import find_packaged_question_set
from agentflow_core.evals.run_models import EvaluationModelConfig
from agentflow_core.evals.run_requests import EvaluationCandidateCreateRequest, EvaluationRunCreateRequest
from agentflow_core.evals.tool_behavior import blocks_live_tool
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.llm.llm_config import (
    LLM_CONFIG_KEYS,
    LLMGenerationConfig,
    build_llm_config,
    merge_inherited_llm_config,
)
from agentflow_core.llm.reasoning import ReasoningConfig, ReasoningNotSupportedError, configured_llm_reasoning
from agentflow_core.llm.tenant_model_policy import TenantModelPolicyError
from agentflow_core.llm.tenant_resolution import resolve_tenant_model
from agentflow_core.models.agent_models import AgentConfig
from agentflow_core.models.candidate_config_overrides import (
    CANDIDATE_PROMPT_LIST_FIELDS,
    SETUP_KEY,
    CandidateConfigOverrides,
    CandidateRuntimeOverrides,
    PromptBlockChange,
    RecordedSetup,
    ResourceChanges,
    candidate_resource_overrides,
    recorded_setup,
)
from agentflow_core.prompts.prompt_config_service import get_prompt_config_service
from agentflow_core.runtime_resources.composition import runtime_resource_catalog
from agentflow_core.tools.tool_service import ToolService
from agentflow_core.utils.db_session import session_scope
from agentflow_core.utils.inline_prompt_block import InlinePromptBlock
from agentflow_core.utils.validation import validation_error_summary


@dataclass(frozen=True)
class CandidateResolutionContext:
    """The agent state a candidate may select from: assigned tools and entitled skills/artifacts."""

    source_agent: AgentConfig
    tool_ids: set[str]
    tool_names: dict[str, str]
    skill_ids: set[str]
    artifact_ids: set[str]


async def load_candidate_resolution_context(db: Any, agent_id: str) -> CandidateResolutionContext:
    source_agent = await AgentDefinitionStore(db).get_agent(agent_id)
    if source_agent is None:
        raise ApiError(404, ErrorCode.AGENT_NOT_FOUND, "Source agent not found")
    assignments = await get_active_agent_tool_assignments(db, [agent_id])
    skill_ids, artifact_ids = await get_agent_lab_available_resource_ids(db, agent_id)
    tool_ids = set(assignments[agent_id].tool_ids) if agent_id in assignments else set()
    return CandidateResolutionContext(
        source_agent=source_agent,
        tool_ids=tool_ids,
        tool_names={tool.id: tool.name for tool in await ToolService.list_tools_by_ids(sorted(tool_ids))},
        skill_ids=skill_ids,
        artifact_ids=artifact_ids,
    )


def _require_saveable_prompt_blocks(blocks: list[InlinePromptBlock], location: tuple[int | str, ...]) -> None:
    """Reject added blocks placed in the user turn; ``location`` is the blocks' path in the request.

    Saving a candidate stores its added blocks as literal text, which an agent renders only in its system prompt.
    """
    for index, block in enumerate(blocks):
        if block.message != "system":
            path = ".".join(str(part) for part in (*location, index, "message"))
            raise ApiError(
                422,
                ErrorCode.PROMPT_COMPOSITION_INVALID,
                f"{path}: added prompt block '{block.name}' must set message 'system'; a saved agent cannot render an "
                "added block in the user turn",
            )


async def resolve_candidate_overrides(
    config: CandidateConfigOverrides,
    *,
    db: Any,
    agent_id: str,
    tenant_id: str,
    principal: AuthenticatedPrincipal,
    runtime_defaults: dict[str, Any] | None = None,
    context: CandidateResolutionContext | None = None,
    allow_model_fallback: bool = False,
    location: tuple[int | str, ...] = (),
) -> CandidateConfigOverrides:
    """Validate one candidate configuration against the current agent and tenant policy.

    ``location`` is the configuration's path in the caller's request; settings errors name fields under it.
    """
    runtime_overrides = config.runtime_overrides
    if config.prompt_blocks is not None:
        _require_saveable_prompt_blocks(config.prompt_blocks, (*location, "prompt_blocks"))
    if context is None:
        context = await load_candidate_resolution_context(db, agent_id)

    def resolve_values(
        values: list[str] | None,
        label: str,
        allowed_ids: set[str],
    ) -> list[str] | None:
        if values is None:
            return None

        missing = [value for value in values if value not in allowed_ids]
        if missing:
            raise ApiError(
                422,
                ErrorCode.AGENT_LAB_RECOMMENDATION_RESOURCE_NOT_FOUND,
                f"Configuration references unknown {label}: {sorted(set(missing))}",
            )
        if len(values) != len(set(values)):
            raise ApiError(
                422,
                ErrorCode.AGENT_LAB_RECOMMENDATION_ASSIGNMENTS_DUPLICATED,
                f"Configuration contains duplicate {label} assignments",
            )
        return list(values)

    selected_tools = resolve_values(config.selected_tools, "tools", context.tool_ids)
    selected_skills = resolve_values(config.skills, "skills", context.skill_ids)
    selected_artifacts = resolve_values(config.artifacts, "artifacts", context.artifact_ids)

    # Derived playbooks/outputs and run scopes must compose under the same
    # dependency graph the run uses; an incomplete selection fails here.

    selected_tool_ids = context.tool_ids if selected_tools is None else set(selected_tools)
    try:
        await runtime_resource_catalog(
            db=db,
            agent_id=agent_id,
            skill_scope=selected_skills,
            artifact_scope=selected_artifacts,
            tool_names=frozenset(name for tool_id, name in context.tool_names.items() if tool_id in selected_tool_ids),
        )
    except ValueError as exc:
        raise ApiError(422, ErrorCode.AGENT_LAB_RECOMMENDATION_CONFIG_INVALID, str(exc)) from exc

    source_llm_config = dict(
        runtime_defaults if runtime_defaults is not None else context.source_agent.llm_config or {}
    )
    requested_model = runtime_overrides.model or source_llm_config.get("model")
    effective_response_format = (
        runtime_overrides.response_format
        if runtime_overrides.response_format is not None
        else source_llm_config.get("response_format")
    )
    require_json_schema = (
        isinstance(effective_response_format, dict) and effective_response_format.get("type") == "json_schema"
    )
    require_json_object = (
        isinstance(effective_response_format, dict) and effective_response_format.get("type") == "json_object"
    )
    require_tools = bool(selected_tools if selected_tools is not None else context.tool_ids)
    try:
        resolved_model = await resolve_tenant_model(
            tenant_id,
            requested_model,
            task="the candidate configuration",
            principal=principal,
            allow_fallback=allow_model_fallback,
            require_tools=require_tools,
            require_json_object=require_json_object,
            require_json_schema=require_json_schema,
        )
    except TenantModelPolicyError as exc:
        raise ApiError(422, ErrorCode.TENANT_MODEL_POLICY_VIOLATION, str(exc)) from exc
    if runtime_overrides.model is not None:
        runtime_overrides = runtime_overrides.model_copy(update={"model": resolved_model.model})

    merged_llm_config = merge_inherited_llm_config(
        source_llm_config,
        {
            "model": resolved_model.model,
            **{
                key: value
                for key, value in runtime_overrides.model_dump(exclude_none=True).items()
                if key in LLM_CONFIG_KEYS
            },
        },
    )
    try:
        build_llm_config(merged_llm_config, field_name="Agent Lab runtime settings")
        LLMGenerationConfig.model_validate(
            {key: value for key, value in merged_llm_config.items() if key != "response_format"}
        )
    except ReasoningNotSupportedError:
        raise
    except ValueError as exc:
        if isinstance(exc, ValidationError):
            reasoning_error = next(
                (
                    error.get("ctx", {}).get("error")
                    for error in exc.errors(include_url=False)
                    if isinstance(error.get("ctx", {}).get("error"), ReasoningNotSupportedError)
                ),
                None,
            )
            if reasoning_error is not None:
                raise reasoning_error from exc
        raise ApiError(
            422,
            ErrorCode.AGENT_LAB_RUNTIME_SETTINGS_INVALID,
            "These settings cannot run: "
            + (
                validation_error_summary(exc, prefix=(*location, "runtime_overrides"))
                if isinstance(exc, ValidationError)
                else str(exc)
            ),
        ) from exc

    return config.model_copy(
        update={
            "runtime_overrides": CandidateRuntimeOverrides.model_validate(
                runtime_overrides.model_dump(exclude_none=True)
            ),
            "selected_tools": selected_tools,
            "skills": selected_skills,
            "artifacts": selected_artifacts,
        }
    )


def candidate_execution(
    runtime: AgentRuntimeOverrides,
    overrides: CandidateConfigOverrides,
    *,
    inherited_request_overrides: dict[str, Any],
) -> tuple[str, ReasoningConfig, dict[str, Any]]:
    """The model, reasoning and exact per-call request settings one resolved candidate dispatches with.

    ``inherited_request_overrides`` are settings the candidate builds on (a Lab draft's retained source
    attempt); added and removed prompt blocks extend the inherited lists, resource selections replace them.
    """
    values = runtime.model_dump(mode="json", exclude_none=True)
    reasoning = configured_llm_reasoning(values)
    if runtime.model is None or reasoning is None:
        raise ApiError(
            409,
            ErrorCode.AGENT_LAB_MODEL_SETTINGS_REQUIRED,
            "The proposed model and reasoning settings must be explicit",
        )
    EvaluationCandidateCreateRequest(model_id=runtime.model, reasoning=reasoning)
    request_overrides = merge_inherited_llm_config(
        inherited_request_overrides,
        runtime.model_dump(mode="json", exclude_none=True, exclude={"reasoning"}),
    )
    request_overrides.pop("model")
    for field, value in overrides.resource_values().items():
        if value is not None:
            request_overrides[field] = (
                [*inherited_request_overrides.get(field, []), *value]
                if field in CANDIDATE_PROMPT_LIST_FIELDS
                else value
            )
    # Validate the exact dispatch shape before persisting a queued attempt.
    BaseAgentRequest.model_validate(
        {
            **request_overrides,
            "message": "validation",
            "message_id": "validation",
            "model": runtime.model,
            "reasoning": reasoning,
        }
    )
    return runtime.model, reasoning, request_overrides


def require_prompt_composition(config: CandidateConfigOverrides, prompt_config: Mapping[str, Any] | None) -> None:
    """Reject removals of blocks the agent does not compose and added blocks whose names are not new and distinct."""
    if not config.prompt_block_removals and not config.prompt_blocks:
        return
    if prompt_config is None:
        raise ApiError(422, ErrorCode.PROMPT_COMPOSITION_INVALID, "The agent's prompt composition is unavailable")
    missing_removals = sorted(set(config.prompt_block_removals or []) - set(prompt_config["block_ids"]))
    if missing_removals:
        raise ApiError(
            422,
            ErrorCode.PROMPT_COMPOSITION_INVALID,
            f"Cannot remove prompt blocks the agent does not compose: {missing_removals}",
        )
    composed = set(prompt_config["block_ids"]) - set(config.prompt_block_removals or [])
    added = [block.name for block in config.prompt_blocks or []]
    conflicting = sorted({name for name in added if name in composed or added.count(name) > 1})
    if conflicting:
        raise ApiError(
            422,
            ErrorCode.PROMPT_COMPOSITION_INVALID,
            f"Added prompt blocks must have new, distinct names: {conflicting}",
        )


async def resolve_run_candidates(
    request: EvaluationRunCreateRequest,
    configurations: list[EvaluationModelConfig],
    principal: AuthenticatedPrincipal,
) -> list[EvaluationModelConfig]:
    """Replace each overriding candidate's configuration with its resolved, exact dispatch settings.

    ``configurations`` are the request's candidates in order as run-again inheritance built them; a candidate
    without overrides keeps its configuration, with an inherited setup resolved again for this launcher and the agent
    as it is now.
    """
    resolved_configurations = []
    for index, (candidate, configuration) in enumerate(zip(request.candidates, configurations, strict=True)):
        candidate_path = ("candidates", index, "overrides")
        if candidate.overrides is None:
            resolved_configurations.append(
                await _with_current_setup(
                    configuration, request.agent_id, principal, ".".join(map(str, candidate_path))
                )
            )
            continue
        db = await get_database()
        _require_saveable_prompt_blocks(
            candidate.overrides.prompt_blocks.unsaved, (*candidate_path, "prompt_blocks", "unsaved")
        )
        blocks = await _resolve_prompt_block_change(request.agent_id, principal, candidate.overrides.prompt_blocks)
        setup, selected_tools = await resolve_setup(
            db,
            request.agent_id,
            principal,
            ".".join(map(str, candidate_path)),
            candidate.overrides.resource_changes(),
            candidate.overrides.prompt_blocks.add,
            [block.name for block in candidate.overrides.prompt_blocks.unsaved],
        )
        with proposed_setup_scope(setup.proposed if setup is not None else None):
            context = await load_candidate_resolution_context(db, request.agent_id)
            resolved = await resolve_candidate_overrides(
                CandidateConfigOverrides(
                    **blocks,
                    selected_tools=selected_tools,
                    runtime_overrides=CandidateRuntimeOverrides(
                        **candidate.overrides.runtime_overrides.model_dump(exclude_unset=True),
                        model=candidate.model_id,
                        reasoning=candidate.reasoning,
                    ),
                ),
                db=db,
                agent_id=request.agent_id,
                tenant_id=principal.tenant_name,
                principal=principal,
                location=candidate_path,
                context=context,
            )
        try:
            model, reasoning, request_overrides = candidate_execution(
                AgentRuntimeOverrides.model_validate(resolved.runtime_values()),
                resolved,
                inherited_request_overrides={},
            )
        except ValidationError as exc:
            raise ApiError(
                422,
                ErrorCode.EVAL_CANDIDATE_SETTINGS_INVALID,
                f"The candidate settings cannot run: {validation_error_summary(exc, prefix=candidate_path)}",
            ) from exc
        if setup is not None:
            request_overrides[SETUP_KEY] = setup.model_dump(mode="json")
        resolved_configurations.append(
            EvaluationModelConfig(
                model_id=model, reasoning=reasoning, request_overrides=request_overrides, label=candidate.label
            )
        )
    return resolved_configurations


async def resolve_launched_candidates(
    request: EvaluationRunCreateRequest,
    configurations: list[EvaluationModelConfig],
    principal: AuthenticatedPrincipal,
    questions: tuple[Sequence[str], Sequence[EvaluationQuestionInput] | None],
) -> list[EvaluationModelConfig]:
    """``resolve_run_candidates`` for a launch of ``questions``, which must acknowledge exactly
    ``tool_effects_to_acknowledge``."""
    resolved = await resolve_run_candidates(request, configurations, principal)
    expected = (await preflight_tool_effects(request.agent_id, resolved, questions))["tool_effects_to_acknowledge"]
    if sorted(request.acknowledged_tool_effects) != expected:
        raise ApiError(
            422,
            ErrorCode.EVAL_CANDIDATE_SETTINGS_INVALID,
            f"acknowledged_tool_effects must name exactly the tools preflight lists in tool_effects_to_acknowledge, "
            f"now {expected}",
            {"tool_effects_to_acknowledge": list(expected)},
        )
    return resolved


class PreflightToolEffects(AddedToolEffects):
    tool_effects_to_acknowledge: list[str]


async def preflight_tool_effects(
    agent_id: str,
    configurations: list[EvaluationModelConfig],
    questions: tuple[Sequence[str], Sequence[EvaluationQuestionInput] | None],
) -> PreflightToolEffects:
    """The tools the candidates add that have declared or undeclared effects, and those a launch must acknowledge:
    all of them when any of the run's questions runs tools live.

    ``questions`` are the run's question set ids and, when it reruns a source run's, those questions. An isolated
    question answers such tools only from its saved responses, so a run of only isolated questions acknowledges none.
    """
    effects = await added_tool_effects(agent_id, [c.request_overrides for c in configurations])
    named = _named_tool_effects(effects)
    acknowledge = named if await _validate_question_tools(*questions) else []
    return {**effects, "tool_effects_to_acknowledge": acknowledge}


def _named_tool_effects(effects: AddedToolEffects) -> list[str]:
    return sorted({*effects["added_tools_with_effects"], *effects["added_tools_with_undeclared_effects"]})


async def saved_question_tool_policies(question_set_ids: Sequence[str]) -> Sequence[sa.Row[Any]]:
    """Load distinct policy inputs across all saved sets without fetching prompts or mock results."""
    item = EvaluationQuestionSetItem
    statement = (
        sa.select(
            item.tool_effects_mode,
            sa.func.coalesce(item.eval_environment, EvaluationQuestionSet.eval_environment),
            sa.func.jsonb_path_query_array(item.turns, sa.cast("$[*].required_tool_calls[*]", JSONPATH), type_=JSONB),
            sa.func.jsonb_path_query_array(item.tool_mocks, sa.cast("$[*].tool_name", JSONPATH), type_=JSONB),
        )
        .join(EvaluationQuestionSet, item.question_set_id == EvaluationQuestionSet.id)
        .where(item.question_set_id.in_(question_set_ids))
        .distinct()
    )
    async with session_scope(await get_database(), None) as scoped:
        return (await scoped.execute(statement)).all()


async def _validate_question_tools(
    question_set_ids: Sequence[str], snapshot_questions: Sequence[EvaluationQuestionInput] | None
) -> bool:
    """Reject required calls excluded by the environment or isolation, and report whether any question is live."""
    isolated: set[str] = set()
    live = False

    def check(mode, environment, required, mocked):
        nonlocal live
        live |= mode != "isolated"
        if not required:
            return
        names = set(required)
        if environment is not None:
            permitted = eval_environment_available_tools(environment)
            if permitted is not None and not names <= permitted:
                raise ApiError(
                    422,
                    ErrorCode.EVAL_CANDIDATE_SETTINGS_INVALID,
                    f"Required tools unavailable in {environment}: {sorted(names - permitted)}",
                )
            names.difference_update(eval_environment_mocked_tools(environment))
        if mode == "isolated":
            isolated.update(names.difference(mocked))

    def inspect_question(question: EvaluationQuestionInput, default_environment: str | None) -> None:
        check(
            question.tool_effects_mode,
            question.eval_environment or default_environment,
            [name for turn in question.turns for name in turn.required_tool_calls],
            [mock.tool_name for mock in question.tool_mocks],
        )

    saved = []
    if snapshot_questions is not None:
        for question in snapshot_questions:
            inspect_question(question, None)
    else:
        for question_set_id in question_set_ids:
            packaged = find_packaged_question_set(question_set_id)
            if packaged is None:
                saved.append(question_set_id)
            else:
                for question in packaged.questions:
                    inspect_question(question, packaged.eval_environment)
    if saved:
        for row in await saved_question_tool_policies(saved):
            check(*row)
    if isolated:
        blocked = sorted(
            tool.name
            for tool in await available_mock_tools()
            if tool.name in isolated and blocks_live_tool("isolated", tool)
        )
        if blocked:
            raise ApiError(
                422,
                ErrorCode.EVAL_CANDIDATE_SETTINGS_INVALID,
                f"Required tools need a saved response in isolated mode: {blocked}",
            )
    return live


async def _with_current_setup(
    configuration: EvaluationModelConfig, agent_id: str, principal: AuthenticatedPrincipal, location: str
) -> EvaluationModelConfig:
    """A run-again candidate with the changes its source recorded, resolved as a new launch of them would be."""
    if recorded_setup(configuration.request_overrides) is None:
        return configuration
    assert configuration.request_overrides is not None, "A recorded setup lives in the request overrides"
    return dataclasses.replace(
        configuration,
        request_overrides=await _current_setup_overrides(
            configuration.request_overrides, agent_id, principal, location
        ),
    )


async def _current_setup_overrides(
    request_overrides: dict[str, Any], agent_id: str, principal: AuthenticatedPrincipal, location: str
) -> dict[str, Any]:
    """``request_overrides`` with the setup they record resolved again for ``principal`` and the agent as it is now."""
    setup = recorded_setup(request_overrides)
    assert setup is not None, "Only a recorded setup is resolved again"
    unsaved = candidate_resource_overrides(request_overrides).prompt_blocks
    current, selected_tools = await resolve_setup(
        await get_database(),
        agent_id,
        principal,
        location,
        setup.requested,
        [] if setup.proposed is None else setup.proposed.prompt_block_ids,
        [] if unsaved is None else [block.name for block in unsaved],
    )
    assert current is not None, "A recorded setup changes something"
    resolved = {**request_overrides, SETUP_KEY: current.model_dump(mode="json")}
    if selected_tools is not None:
        resolved["selected_tools"] = selected_tools
    return resolved


async def resolve_setup(
    db: Any,
    agent_id: str,
    principal: AuthenticatedPrincipal,
    location: str,
    requested: ResourceChanges,
    added_block_ids: list[str],
    unsaved_block_names: list[str],
) -> tuple[RecordedSetup | None, list[str] | None]:
    """The setup these changes resolve to for ``principal``, and the tool selection a setup that only removes tools
    runs as; launching, running again and rerunning all resolve through here."""
    resolved = await resolve_candidate_setup(
        requested,
        added_block_ids,
        unsaved_block_names,
        db=db,
        agent_id=agent_id,
        principal=principal,
        location=location,
        saved_on="source",
    )
    setup = None if resolved is None else resolved.recorded
    if setup is None or setup.proposed is not None:
        return setup, None
    assigned = (await load_candidate_resolution_context(db, agent_id)).tool_ids
    return setup, sorted(assigned - set(requested.tools.remove))


async def require_rerunnable_setups(
    sources: Sequence[EvaluationCandidateAttempt],
    questions: Sequence[EvaluationQuestion],
    principal: AuthenticatedPrincipal,
    request: EvaluationRerunRequest,
) -> None:
    """Refuse a rerun of ``sources`` that their launch would refuse now.

    Each recorded setup is resolved again for ``principal`` and must still resolve to what it recorded, and a rerun
    of a question that runs tools live must acknowledge exactly the tools with effects its setups add.
    """
    live_question_ids = {question.id for question in questions if question.tool_effects_mode != "isolated"}
    live_positions = {s.candidate_position for s in sources if s.question_id in live_question_ids}
    by_candidate = {s.candidate_position: s for s in sources if recorded_setup(s.request_overrides) is not None}
    live: dict[str, list[dict[str, Any]]] = {}
    for source in by_candidate.values():
        assert source.request_overrides is not None, "A recorded setup lives in the request overrides"
        location = f"candidate {source.label or source.candidate_position + 1}"
        current = await _current_setup_overrides(source.request_overrides, source.agent_id, principal, location)
        recorded, resolved = recorded_setup(source.request_overrides), recorded_setup(current)
        assert recorded is not None and resolved is not None, "Both overrides record a setup"
        unchanged = resolved.model_dump(include={"proposed"}) == recorded.model_dump(include={"proposed"})
        if not unchanged or current.get("selected_tools") != source.request_overrides.get("selected_tools"):
            raise ApiError(
                409,
                ErrorCode.EVALUATION_RERUN_CONFLICT,
                f"{location}: the agent changed since this run recorded the setup; start a new comparison",
            )
        if source.candidate_position in live_positions:
            live.setdefault(source.agent_id, []).append(current)
    expected = sorted(
        {
            name
            for agent, setups in live.items()
            for name in _named_tool_effects(await added_tool_effects(agent, setups))
        }
    )
    if sorted(request.acknowledged_tool_effects) != expected:
        raise ApiError(
            422,
            ErrorCode.EVAL_CANDIDATE_SETTINGS_INVALID,
            f"acknowledged_tool_effects must name exactly the tools with effects the rerun's live questions run, now "
            f"{expected}",
            {"tool_effects_to_acknowledge": list(expected)},
        )


async def _resolve_prompt_block_change(
    agent_id: str, principal: AuthenticatedPrincipal, change: PromptBlockChange
) -> dict[str, Any]:
    """The change's unsaved blocks and removals as request prompt settings, checked against the agent's prompt; its
    added saved blocks are part of the setup."""
    if change.unsaved == [] and change.remove == []:
        return {}
    prompt_config = await (await get_prompt_config_service()).get_effective_prompt_config(
        agent_id=agent_id, user_id=principal.user_id
    )
    composed = set() if prompt_config is None else set(prompt_config["block_ids"])
    replaced = [block.name for block in change.unsaved if block.name in composed and block.name not in change.remove]
    blocks = {"prompt_blocks": change.unsaved or None, "prompt_block_removals": [*change.remove, *replaced] or None}
    require_prompt_composition(CandidateConfigOverrides(**blocks), prompt_config)
    return blocks
