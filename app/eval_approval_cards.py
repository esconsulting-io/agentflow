"""What the approval cards of an evaluation launch, apply and rollback say changes on the live agent.

One change is a setting (``{"setting", "from", "to"}``, each side the value the agent's turns run with) or the
members one resource gains and loses (``{"resource", "added", "removed"}``), everything by its display name.
"""

from collections.abc import Mapping, Sequence
from typing import Any, cast

from pydantic import JsonValue
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.candidate_config import load_candidate_resolution_context
from app.endpoints.eval_report_responses import EvaluationCandidateReportResponse
from app.endpoints.evals import EvaluationRunCandidateResponse
from framework.database.connection import get_database, tenant_session_scope
from framework.database.migration_models import ArtifactModel, KnowledgeBaseModel, SkillModel, ToolModel
from framework.evals.run_requests import EvaluationCandidateCreateRequest
from framework.llm.llm_config import merge_inherited_llm_config
from framework.llm.reasoning import ReasoningConfig, reasoning_in_use
from framework.models.agent_lab_source_change import RetainedSourceConfiguration, RetainedSourceSettings
from framework.models.candidate_config_overrides import AgentLabEvaluatedOverrides, EvaluationCandidateOverrides
from framework.services.agent_lab_source_changes import current_source_settings, restored_settings
from framework.services.tenant_llm_service import TenantModelPolicy, resolved_agent_llm_config
from framework.tools.registry import tool_registry
from framework.utils.display_name import resolve_tool_display_name

Change = dict[str, JsonValue]
_RESOURCE_MODELS: dict[str, Any] = {
    "tools": ToolModel,
    "skills": SkillModel,
    "artifacts": ArtifactModel,
    "knowledge_bases": KnowledgeBaseModel,
}


def _settings_in_use(settings: RetainedSourceSettings, policy: TenantModelPolicy) -> dict[str, JsonValue]:
    """The settings an agent's turns run with, its reasoning named by the effort the model thinks at."""
    values = settings.model_dump(mode="json")
    llm_config = values.pop("llm_config")
    resolved = resolved_agent_llm_config(policy, llm_config)
    in_use: dict[str, JsonValue] = {**llm_config, **cast(dict[str, JsonValue], resolved), **values}
    if resolved["model"] is not None and resolved["reasoning"] is not None:
        in_use["reasoning"] = reasoning_in_use(
            ReasoningConfig.model_validate(resolved["reasoning"]), resolved["model"]
        ).model_dump(mode="json", exclude_none=True)
    return in_use


async def _named(kind: str, ids: set[str], session: AsyncSession | None = None) -> list[Change]:
    """The ``kind`` resources with these ids, by display name."""
    if not ids:
        return []
    model = _RESOURCE_MODELS[kind]
    async with tenant_session_scope(session) as scoped:
        rows: list[Any] = list(await scoped.scalars(select(model).where(model.id.in_(ids))))
    if kind == "tools":
        names = [
            resolve_tool_display_name(
                name=row.name,
                decorator_label=getattr(
                    tool_registry.get_tool(row.name), "label", row.configuration.get("display_name")
                ),
            )
            for row in rows
        ]
    else:
        names = [row.label if kind == "artifacts" else row.name for row in rows]
    return [{"name": name} for name in sorted(names)]


def _changes(
    now: RetainedSourceSettings,
    to: RetainedSourceSettings,
    policy: TenantModelPolicy,
    resources: Mapping[str, tuple[list[Change], list[Change]]],
) -> list[Change]:
    """Every difference between the live agent and what it becomes; ``resources`` maps a kind to what it gains and
    loses. A setting the change does not write is left out, even where its value follows the model."""
    stored_now, stored_to = (
        {**settings.llm_config, **settings.model_dump(mode="json", exclude={"llm_config"})} for settings in (now, to)
    )
    used_now, used_to = _settings_in_use(now, policy), _settings_in_use(to, policy)
    written = {key for key in stored_now.keys() | stored_to.keys() if stored_now.get(key) != stored_to.get(key)}
    settings: list[Change] = [
        {"setting": key, "from": used_now.get(key), "to": used_to.get(key)}
        for key in ("model", "reasoning", *sorted(written - {"model", "reasoning"}))
        if used_now.get(key) != used_to.get(key)
    ]
    return settings + [
        {"resource": kind, "added": cast(JsonValue, added), "removed": cast(JsonValue, removed)}
        for kind, (added, removed) in resources.items()
        if added or removed
    ]


def _candidate_settings(
    now: RetainedSourceSettings, candidate: EvaluationCandidateCreateRequest | EvaluationRunCandidateResponse
) -> RetainedSourceSettings:
    """The live agent's settings with the candidate's written over them, as applying it stores them."""
    stated = {} if candidate.overrides is None else candidate.overrides.runtime_overrides.model_dump(mode="json")
    reasoning = candidate.reasoning.model_dump(mode="json", exclude_none=True)
    values = now.model_dump(mode="json")
    own = {key: value for key, value in stated.items() if key in values}
    generation = {key: value for key, value in stated.items() if key not in values}
    return RetainedSourceSettings.model_validate(
        {
            **values,
            **own,
            "llm_config": merge_inherited_llm_config(
                now.llm_config, {**generation, "model": candidate.model_id, "reasoning": reasoning}
            ),
        }
    )


async def candidate_changes(
    agent_id: str,
    candidates: Sequence[EvaluationCandidateCreateRequest | EvaluationRunCandidateResponse],
    policy: TenantModelPolicy,
) -> list[list[Change]]:
    """What each candidate changes on its agent as it is now."""
    now = await current_source_settings(agent_id)
    available = await load_candidate_resolution_context(await get_database(), agent_id)
    changes = []
    for candidate in candidates:
        overrides = EvaluationCandidateOverrides() if candidate.overrides is None else candidate.overrides
        if isinstance(overrides, AgentLabEvaluatedOverrides):
            resources: dict[str, tuple[list[Change], list[Change]]] = {
                kind: ([], await _named(kind, set() if selected is None else current - set(selected)))
                for kind, current, selected in (
                    ("tools", available.tool_ids, overrides.selected_tools),
                    ("skills", available.skill_ids, overrides.skills),
                    ("artifacts", available.artifact_ids, overrides.artifacts),
                )
            }
            added_blocks: list[Change] = [
                {"name": block.name, "body": block.body} for block in overrides.prompt_blocks or []
            ]
            removed_blocks: list[Change] = [{"name": name} for name in overrides.prompt_block_removals or []]
        else:
            resources = {
                kind: (await _named(kind, set(change.add)), await _named(kind, set(change.remove)))
                for kind, change in (
                    ("tools", overrides.tools),
                    ("skills", overrides.skills),
                    ("artifacts", overrides.artifact_types),
                    ("knowledge_bases", overrides.knowledge_bases),
                )
            }
            resources["skills"][0].extend({"name": skill.name} for skill in overrides.skills.unsaved)
            added_blocks = [
                *({"name": block.name, "body": block.body} for block in overrides.prompt_blocks.unsaved),
                *({"name": block_id} for block_id in overrides.prompt_blocks.add),
            ]
            removed_blocks = [{"name": block_id} for block_id in overrides.prompt_blocks.remove]
        resources["prompt_blocks"] = (added_blocks, removed_blocks)
        changes.append(_changes(now, _candidate_settings(now, candidate), policy, resources))
    return changes


async def rollback_changes(
    agent_id: str, before: RetainedSourceConfiguration, after: RetainedSourceConfiguration, policy: TenantModelPolicy
) -> list[Change]:
    """What undoing a source change gives the agent back: only what the change altered, so what a deploy added since
    stays out."""
    now = await current_source_settings(agent_id)
    resources = {
        kind: (await _named(kind, set(old) - set(new)), await _named(kind, set(new) - set(old)))
        for kind, old, new in (
            ("tools", before.tool_ids, after.tool_ids),
            ("skills", before.skill_ids, after.skill_ids),
            ("artifacts", before.artifact_ids, after.artifact_ids),
        )
    }
    bodies = {block.block_id: block.body for block in before.owned_prompt_blocks}
    resources["prompt_blocks"] = (
        [
            {"name": name, **({"body": bodies[name]} if bodies.get(name) is not None else {})}
            for name in before.block_ids
            if name not in after.block_ids
        ],
        [{"name": name} for name in after.block_ids if name not in before.block_ids],
    )
    return _changes(now, restored_settings(now, before, after), policy, resources)


def candidate_results(report: EvaluationCandidateReportResponse) -> dict[str, JsonValue]:
    """A candidate's results as an approver compares them; cost and latency are means per execution."""
    return {
        "passed_attempts": report.passed_attempts,
        "scored_attempts": report.scored_attempts,
        "planned_attempts": report.planned_attempts,
        "cost_usd": report.cost.value,
        "latency_seconds": report.latency.value,
    }
