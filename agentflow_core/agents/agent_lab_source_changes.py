"""Explicit source settings, prompt and assignment commits with exact rollback; shared definitions stay current.

A candidate's resource changes are saved here too, through the services an admin's save uses: setup resolution saves
them and rolls them back, so a run gets the rows the save would leave, and promotion saves the same changes on the
source agent or on its fork in the caller's transaction.
"""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
import json
from typing import Any, Literal, TypedDict, cast
import uuid
from uuid import UUID, uuid4

from pydantic import ValidationError
import sqlalchemy as sa
from sqlalchemy import func, literal, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.audit.catalog_audit_service import record_catalog_mutation
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore, lock_agent_model_policy_in_session
from agentflow_core.catalog.agent_resource_tool_requirements import (
    InvalidToolAssignmentsError,
    PrivateToolAssignmentError,
    lock_catalog_resource_assignments,
)
from agentflow_core.catalog.evaluation_config_integrity import (
    capture_configuration,
    person_assignment_config,
    require_configuration_fingerprint,
    require_person_editable_configuration,
)
from agentflow_core.catalog.guardrail_assignments import GuardrailAssignmentStore
from agentflow_core.catalog_authoring.agent_catalog_store import (
    AgentCatalogStore,
    attach_agent_resource_with_required_tools,
)
from agentflow_core.catalog_authoring.content_catalog_store import ContentCatalogStore
from agentflow_core.catalog_scope_policy import can_manage_catalog_owner, can_read_catalog_owner
from agentflow_core.database.agent_definition_history import agent_definition_document
from agentflow_core.database.catalog_locks import acquire_locks, agent_lock_key
from agentflow_core.database.connection import get_database, resolved_tenant_name
from agentflow_core.database.migration_models import (
    Agent,
    AgentDefinitionVersion,
    AgentLabSourceChange,
    PromptBlock,
    SkillModel,
)
from agentflow_core.database.prompt_block_history import capture_prompt_block_history, persist_prompt_block_history
from agentflow_core.database.prompt_store import PromptStore
from agentflow_core.database.proposed_assignments import ASSIGNMENT_COLUMNS
from agentflow_core.evals.agent_lab_source_change import (
    AgentLabSourceChangeReceipt,
    RetainedAssignmentRows,
    RetainedGuardrailInstance,
    RetainedSourceConfiguration,
    RetainedSourceSettings,
)
from agentflow_core.evals.evaluation_lab import (
    SOURCE_CHANGE_EVIDENCE,
    AgentLabPromotionEvidence,
    EvaluationRunApplyEvidence,
    source_change_validation,
)
from agentflow_core.execution_contract import ExecutionType
from agentflow_core.guardrails.catalog import (
    GuardrailInstanceSettings,
    GuardrailNotFoundError,
    GuardrailUnavailableError,
    PreparedGuardrailAssignment,
    prepare_agent_guardrail,
    write_agent_guardrail,
)
from agentflow_core.guardrails.definition import GuardrailCadence, GuardrailViolationAction
from agentflow_core.guardrails.validation import GuardrailInvalidError
from agentflow_core.identity.authorization import (
    AGENT_CONFIGURATION_DENIED_MESSAGE,
    principal_can_change_owned_resource,
)
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.models.agent_models import SYSTEM_AGENT_OVERRIDDEN_FIELDS
from agentflow_core.models.candidate_config_overrides import ResourceChange, ResourceChanges, SkillChange
from agentflow_core.models.proposed_setup import AssignmentChange, unsaved_skill_id
from agentflow_core.prompts.catalog import build_agent_prompt_block_catalog, prompt_block_snapshots
from agentflow_core.prompts.prompt_config_service import get_prompt_config_service, invalidate_prompt_block_caches
from agentflow_core.skills.content_review import skill_review_flags
from agentflow_core.skills.draft import SkillDraftContent
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.utils.db_session import session_scope, write_scope
from agentflow_core.utils.invariants import present
from agentflow_core.utils.json_types import JsonObject


class SourceChangeConflict(ValueError):
    pass


@dataclass(frozen=True)
class PreparedChanges:
    """A candidate's requested resource changes with its guardrail assignments validated, and any changed model or
    policy probed, once; every save of the changes writes these prepared assignments."""

    requested: ResourceChanges
    guardrails: tuple[PreparedGuardrailAssignment, ...]


def _require_actor(principal: AuthenticatedPrincipal) -> None:
    """A user of this tenant reviews every source change; changing an agent also requires the owner rule."""
    if principal.tenant_name != resolved_tenant_name():
        raise PermissionError("Source changes require the authenticated tenant")
    if principal.principal_kind != "human":
        raise PermissionError("Source changes require a user's explicit review")


_VALIDATION_FIELDS = frozenset(
    {
        "validation_run_id",
        "validation_candidate_position",
        "validation_question_count",
        "validation_trials_per_question",
    }
)


def _review_identity(evidence: AgentLabPromotionEvidence | EvaluationRunApplyEvidence) -> tuple[str, str, str]:
    """The receipt's session, candidate and message identities for the reviewed selection."""
    if isinstance(evidence, EvaluationRunApplyEvidence):
        return evidence.run_id, f"position:{evidence.candidate_position}", "evaluation_run"
    return evidence.session_id, evidence.candidate_id, evidence.message_id


def _evidence_origin(
    evidence: AgentLabPromotionEvidence | EvaluationRunApplyEvidence,
) -> Literal["agent_lab", "evaluation_run"]:
    return "evaluation_run" if isinstance(evidence, EvaluationRunApplyEvidence) else "agent_lab"


def source_change_receipt(row: Any) -> AgentLabSourceChangeReceipt:
    evidence = SOURCE_CHANGE_EVIDENCE.validate_python(row.validation)
    return AgentLabSourceChangeReceipt(
        **{
            name: getattr(row, name)
            for name in AgentLabSourceChangeReceipt.model_fields
            if name not in _VALIDATION_FIELDS and name != "origin"
        },
        origin=_evidence_origin(evidence),
        **source_change_validation(evidence),
    )


def _require_prompt_read(configuration: RetainedSourceConfiguration, principal: AuthenticatedPrincipal) -> None:
    if any(not can_read_catalog_owner(block.owner_scope, principal) for block in configuration.owned_prompt_blocks):
        raise PermissionError("The current scope cannot review the source's retained prompt definitions")


_SOURCE_STATE = text("""
    SELECT jsonb_build_object(
        'tool_ids', COALESCE((SELECT jsonb_agg(tool_id::text ORDER BY tool_id)
            FROM agent_tools WHERE agent_id=:id AND archived_at IS NULL), '[]'::jsonb),
        'knowledge_base_ids', COALESCE((SELECT jsonb_agg(knowledge_base_id::text ORDER BY knowledge_base_id)
            FROM agent_knowledge_bases WHERE agent_id=:id AND archived_at IS NULL), '[]'::jsonb),
        'skill_ids', COALESCE((SELECT jsonb_agg(skill_id::text ORDER BY skill_id)
            FROM agent_skills WHERE agent_id=:id AND archived_at IS NULL), '[]'::jsonb),
        'artifact_ids', COALESCE((SELECT jsonb_agg(artifact_id::text ORDER BY artifact_id)
            FROM agent_artifacts WHERE agent_id=:id AND archived_at IS NULL), '[]'::jsonb),
        'block_ids', (SELECT to_jsonb(block_ids) FROM prompt_configs WHERE agent_id=:id AND user_id IS NULL),
        'prompt_configuration_source', (SELECT configuration_source
            FROM prompt_configs WHERE agent_id=:id AND user_id IS NULL),
        'owned_prompt_blocks', COALESCE((SELECT jsonb_agg(jsonb_build_object(
            'block_id',name,'body',body,'description',description,'message',message,'type',block_type,
            'mode',mode,'scope',scope,'tags',tags,'order',order_index,'ttl',ttl,'owner_scope',owner_scope,
            'available',available) ORDER BY name) FROM prompt_blocks
            WHERE owner_agent_id=:id AND archived_at IS NULL),'[]'::jsonb),
        'assignment_rows', jsonb_build_object(
            'tools', COALESCE((SELECT jsonb_agg(jsonb_build_object(
                'id',tool_id::text,'assignment_source',assignment_source,'config',config) ORDER BY tool_id)
                FROM agent_tools WHERE agent_id=:id AND archived_at IS NULL), '[]'::jsonb),
            'skills', COALESCE((SELECT jsonb_agg(jsonb_build_object(
                'id',skill_id::text,'assignment_source',assignment_source) ORDER BY skill_id)
                FROM agent_skills WHERE agent_id=:id AND archived_at IS NULL), '[]'::jsonb),
            'artifacts', COALESCE((SELECT jsonb_agg(jsonb_build_object(
                'id',artifact_id::text,'assignment_source',assignment_source) ORDER BY artifact_id)
                FROM agent_artifacts WHERE agent_id=:id AND archived_at IS NULL), '[]'::jsonb)
        ),
        'guardrails', COALESCE((SELECT jsonb_agg(jsonb_build_object(
            'id',g.slug,'guardrail_id',a.guardrail_id::text,'policy',a.policy,'model',a.model,'config',a.config,
            'replacement_message',a.replacement_message,'cadence',a.cadence,
            'check_every_n_messages',a.check_every_n_messages,'on_violation',a.on_violation) ORDER BY g.slug)
            FROM agent_guardrails a JOIN guardrails g ON g.id = a.guardrail_id AND g.archived_at IS NULL
            WHERE a.agent_id=:id AND a.archived_at IS NULL), '[]'::jsonb),
        'personal_composition', EXISTS(SELECT FROM prompt_configs WHERE agent_id=:id AND user_id=:user)
    )
""")


async def _state(
    session: AsyncSession, agent: Any, user_id: str, role: ExecutionType
) -> tuple[RetainedSourceConfiguration, bool]:
    state = (await session.execute(_SOURCE_STATE, {"id": agent.id, "user": user_id})).scalar_one()
    personal = state.pop("personal_composition")
    state["execution_role"] = role.value
    if state["block_ids"] is None:
        raise SourceChangeConflict("Save the source's prompt composition before applying a Lab change")
    state["settings"] = {key: getattr(agent, key) for key in RetainedSourceSettings.model_fields}
    state["system_overridden_fields"] = agent.metadata.get(SYSTEM_AGENT_OVERRIDDEN_FIELDS) if agent.metadata else None
    try:
        return RetainedSourceConfiguration.model_validate(state), personal
    except ValidationError as exc:
        raise SourceChangeConflict("The source's stored settings or prompts are invalid") from exc


async def _locked_agent(db, session: AsyncSession, agent_id: str, principal: AuthenticatedPrincipal):
    """The source agent, locked; ``principal`` must be allowed to change it under the owner rule."""
    await lock_agent_model_policy_in_session(session)
    await acquire_locks(session, [agent_lock_key(agent_id)])
    agent = await AgentDefinitionStore(db).get_agent(agent_id, session=session, for_update=True)
    if agent is None or not agent.is_active:
        raise SourceChangeConflict("The source agent no longer exists")
    if not principal_can_change_owned_resource(principal, agent.created_by_user_id):
        raise PermissionError(AGENT_CONFIGURATION_DENIED_MESSAGE)
    return agent


async def _write_settings(db, session, agent, settings: RetainedSourceSettings, principal, *, restoring: bool):
    old_revision = agent.revision
    before = agent_definition_document(await session.get(Agent, agent.id))
    current = RetainedSourceSettings(**{key: getattr(agent, key) for key in RetainedSourceSettings.model_fields})
    old_settings = current.model_dump(mode="python")
    changes = {key: value for key, value in settings.model_dump(mode="python").items() if value != old_settings[key]}
    await AgentCatalogStore(db)._update_agent_in_session(
        session,
        agent.id,
        changes,
        expected_revision=old_revision,
        actor_user_id=principal.user_id,
        admin_settings_update=not restoring,
    )
    row: Any = await session.get(Agent, agent.id)
    if row.revision == old_revision:
        # Prompt-only changes still need one source version, without inventing settings changes.
        if not row.is_system_agent:
            session.add(
                AgentDefinitionVersion(
                    agent_id=agent.id, revision=old_revision, document=before, superseded_by_user_id=principal.user_id
                )
            )
        row.revision += 1
    await session.flush()
    return present(
        await AgentDefinitionStore(db).get_agent(agent.id, session=session), "the locked agent exists after its update"
    )


async def get_source_change(
    agent_id: str, change_id: str, principal: AuthenticatedPrincipal, *, session: AsyncSession | None = None
) -> Any:
    _require_actor(principal)
    async with session_scope(await get_database(), session) as read_session:
        row = await read_session.scalar(
            select(AgentLabSourceChange).where(
                AgentLabSourceChange.id == change_id, AgentLabSourceChange.agent_id == agent_id
            )
        )
        if row is not None:
            _require_prompt_read(RetainedSourceConfiguration.model_validate(row.before_configuration), principal)
            _require_prompt_read(RetainedSourceConfiguration.model_validate(row.after_configuration), principal)
        return row


async def load_source_change_evidence(
    agent_id: str, change_id: str, principal, *, session: AsyncSession | None = None
) -> AgentLabPromotionEvidence | EvaluationRunApplyEvidence | None:
    _require_actor(principal)
    async with session_scope(await get_database(), session) as read_session:
        evidence = await read_session.scalar(
            select(AgentLabSourceChange.validation).where(
                AgentLabSourceChange.agent_id == agent_id, AgentLabSourceChange.id == change_id
            )
        )
    return SOURCE_CHANGE_EVIDENCE.validate_python(evidence) if evidence is not None else None


def _person_assignments(configuration: RetainedSourceConfiguration) -> list[Any]:
    rows = present(configuration.assignment_rows, "the retained state records assignment rows")
    return [
        [(row.id, person_assignment_config(row.config)) for row in rows.tools if row.assignment_source == "user"],
        [row.id for row in rows.skills if row.assignment_source == "user"],
        [row.id for row in rows.artifacts if row.assignment_source == "user"],
    ]


def _changed_llm_config(before: RetainedSourceConfiguration, after: RetainedSourceConfiguration) -> set[str]:
    old, new = before.settings.llm_config, after.settings.llm_config
    return {key for key in old.keys() | new.keys() if (key in old, old.get(key)) != (key in new, new.get(key))}


def _keeps_applied_state(
    agent: Any, row: Any, actual: RetainedSourceConfiguration, after: RetainedSourceConfiguration
) -> bool:
    """Whether a person has left the source as the change applied it.

    A deploy may refresh what it owns: a built-in agent's settings nobody overrode, assignments nobody decided and a
    composition that follows the code's blocks.
    """
    if agent.revision != row.after_revision:
        return False
    prompts = ("prompt_configuration_source", "block_ids", "owned_prompt_blocks")
    if (actual.prompt_configuration_source, after.prompt_configuration_source) != ("system_default",) * 2 and any(
        getattr(actual, name) != getattr(after, name) for name in prompts
    ):
        return False
    if after.assignment_rows is None:
        if any(getattr(actual, name) != getattr(after, name) for name in ("tool_ids", "skill_ids", "artifact_ids")):
            return False
    elif _person_assignments(actual) != _person_assignments(after):
        return False
    if after.guardrails is not None and actual.guardrails != after.guardrails:
        return False
    if not agent.is_system_agent:
        return actual.settings == after.settings and actual.knowledge_base_ids == after.knowledge_base_ids
    before = RetainedSourceConfiguration.model_validate(row.before_configuration)
    applied, current = after.settings.llm_config, actual.settings.llm_config
    return (
        actual.system_overridden_fields == after.system_overridden_fields
        and all(
            getattr(actual.settings, name) == getattr(after.settings, name)
            for name in RetainedSourceSettings.model_fields.keys() & {*(after.system_overridden_fields or [])}
        )
        and all(
            (key in current, current.get(key)) == (key in applied, applied.get(key))
            for key in _changed_llm_config(before, after)
        )
    )


async def current_source_settings(agent_id: str) -> RetainedSourceSettings:
    agent = present(
        await AgentDefinitionStore(await get_database()).get_agent(agent_id), "the source change's agent exists"
    )
    return RetainedSourceSettings.model_validate(
        {name: getattr(agent, name) for name in RetainedSourceSettings.model_fields}
    )


def restored_settings(
    actual: RetainedSourceSettings, before: RetainedSourceConfiguration, after: RetainedSourceConfiguration
) -> RetainedSourceSettings:
    """The current settings with each one the change wrote back at its earlier value."""
    old = before.settings
    changes = {
        name: getattr(old, name)
        for name in RetainedSourceSettings.model_fields
        if getattr(old, name) != getattr(after.settings, name)
    }
    changed_keys = _changed_llm_config(before, after)
    changes["llm_config"] = {
        **{key: value for key, value in actual.llm_config.items() if key not in changed_keys},
        **{key: value for key, value in old.llm_config.items() if key in changed_keys},
    }
    return actual.model_copy(update=changes)


async def can_rollback_source_change(
    row: Any, principal: AuthenticatedPrincipal, *, session: AsyncSession | None = None
) -> bool:
    """Run the source-state checks :func:`rollback_source_change` makes, without changing anything."""
    db = await get_database()
    async with session_scope(db, session) as read_session:
        agent = await AgentDefinitionStore(db).get_agent(row.agent_id, session=read_session)
        if row.rolled_back_at is not None or agent is None or not agent.is_active:
            return False
        try:
            after = RetainedSourceConfiguration.model_validate(row.after_configuration)
            actual, personal = await _state(read_session, agent, principal.user_id, ExecutionType(after.execution_role))
            return not personal and _keeps_applied_state(agent, row, actual, after)
        except SourceChangeConflict:
            return False


async def source_change_replay(
    agent_id: str, request_id: UUID, request_sha256: str, principal, *, session: AsyncSession | None = None
):
    _require_actor(principal)
    async with session_scope(await get_database(), session) as read_session:
        row: Any = await read_session.scalar(
            select(AgentLabSourceChange).where(
                AgentLabSourceChange.agent_id == agent_id, AgentLabSourceChange.request_id == str(request_id)
            )
        )
        if row is not None and row.request_sha256 != request_sha256:
            raise SourceChangeConflict("This source-change request was already used for another selection")
        if row is None:
            return None
        result = source_change_receipt(row)
        block_ids = set(row.before_configuration["block_ids"]) | set(row.after_configuration["block_ids"])
    # Explicit POST recovery also heals a process interruption after the SQL commit.
    await invalidate_prompt_block_caches(block_ids, tenant_name=principal.tenant_name)
    return result


async def source_changes_for_session(
    session_id: str, *, session: AsyncSession | None = None
) -> list[AgentLabSourceChangeReceipt]:
    columns = [
        getattr(AgentLabSourceChange, name)
        for name in AgentLabSourceChangeReceipt.model_fields
        if name not in _VALIDATION_FIELDS and name != "origin"
    ]
    proof = AgentLabSourceChange.validation
    columns.extend(
        [
            # Session listings only hold Agent Lab selections; evaluation-run changes are keyed by run ID.
            literal("agent_lab").label("origin"),
            proof["validated"]["run_id"].astext.label("validation_run_id"),
            proof["validated"]["candidate_position"].as_integer().label("validation_candidate_position"),
            func.jsonb_array_length(proof["validated"]["questions"]).label("validation_question_count"),
            proof["trials_per_question"].as_integer().label("validation_trials_per_question"),
        ]
    )
    async with session_scope(await get_database(), session) as read_session:
        rows = await read_session.execute(
            select(*columns)
            .where(AgentLabSourceChange.session_id == session_id)
            .order_by(AgentLabSourceChange.created_at.desc(), AgentLabSourceChange.id.desc())
            .limit(25)
        )
        return [AgentLabSourceChangeReceipt.model_validate(dict(row._mapping)) for row in rows]


def _assignment_changes(
    current: Mapping[str, list[str]],
    *,
    tool_ids: list[str] | None,
    skill_ids: list[str] | None,
    artifact_ids: list[str] | None,
) -> dict[str, list[str]]:
    selected = {"tool_ids": tool_ids, "skill_ids": skill_ids, "artifact_ids": artifact_ids}
    return {kind: sorted(ids) for kind, ids in selected.items() if ids is not None and set(ids) != set(current[kind])}


class _AssignmentSelections(TypedDict, total=False):
    tool_ids: list[str]
    skill_ids: list[str]
    artifact_ids: list[str]
    kb_ids: list[str]


async def _replace_assignments(db, session: AsyncSession, agent_id: str, changes: dict[str, list[str]]) -> None:
    selections = {"kb_ids" if kind == "knowledge_base_ids" else kind: ids for kind, ids in changes.items()}
    try:
        await AgentCatalogStore(db).replace_agent_assignments_in_session(
            session, agent_id, **cast(_AssignmentSelections, selections)
        )
    except (InvalidToolAssignmentsError, PrivateToolAssignmentError) as exc:
        raise SourceChangeConflict(str(exc)) from exc


_RESTORE_TOOL_ROWS = text("""
    UPDATE agent_tools AS assignment
    SET assignment_source = retained.assignment_source, config = retained.config, updated_at = CURRENT_TIMESTAMP
    FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS retained(id uuid, assignment_source text, config jsonb)
    WHERE assignment.agent_id = :agent_id AND assignment.tool_id = retained.id AND assignment.archived_at IS NULL
      AND (assignment.assignment_source, assignment.config)
          IS DISTINCT FROM (retained.assignment_source, retained.config)
""")
_RESTORE_RESOURCE_ROWS = {
    table: text(
        f"""
        UPDATE {table} AS assignment
        SET assignment_source = retained.assignment_source, updated_at = CURRENT_TIMESTAMP
        FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS retained(id uuid, assignment_source text)
        WHERE assignment.agent_id = :agent_id AND assignment.{column} = retained.id
          AND assignment.archived_at IS NULL
          AND assignment.assignment_source IS DISTINCT FROM retained.assignment_source
        """  # noqa: S608  # QRY-5[fixed-identifier]: table and column are the literals in this mapping
    )
    for table, column in (("agent_skills", "skill_id"), ("agent_artifacts", "artifact_id"))
}


def _restored_assignment_ids(
    current: Mapping[str, list[str]], before: Mapping[str, list[str]], after: Mapping[str, list[str]]
) -> dict[str, list[str]]:
    """Each assignment kind the change altered, with its alteration undone and later deploy assignments kept."""
    kinds = ("tool_ids", "skill_ids", "artifact_ids", "knowledge_base_ids")
    return {
        kind: sorted({*current[kind]} - ({*after[kind]} - {*before[kind]}) | ({*before[kind]} - {*after[kind]}))
        for kind in kinds
        if {*before[kind]} != {*after[kind]}
    }


async def _restore_assignments(
    db,
    session: AsyncSession,
    agent_id: str,
    actual: RetainedSourceConfiguration,
    before: RetainedSourceConfiguration,
    after: RetainedSourceConfiguration,
    principal_id: str,
) -> None:
    """Undo the change's assignment selection, then its effect on each row's provenance, tool configuration and
    guardrail instances."""
    restored = _restored_assignment_ids(actual.model_dump(), before.model_dump(), after.model_dump())
    if restored:
        await _replace_assignments(db, session, agent_id, restored)
    if before.assignment_rows is None:
        return
    actual_rows, before_rows, after_rows = (
        present(configuration.assignment_rows, "changes that retain assignment rows retain both sides")
        for configuration in (actual, before, after)
    )

    def rows(kind: str) -> list[Any]:
        applied = {row.id: row for row in getattr(after_rows, kind)}
        changed = {row.id: row for row in getattr(before_rows, kind) if applied.get(row.id) != row}
        return [*({row.id: row for row in getattr(actual_rows, kind)} | changed).values()]

    await _restore_assignment_rows(
        session,
        agent_id,
        RetainedAssignmentRows(tools=rows("tools"), skills=rows("skills"), artifacts=rows("artifacts")),
    )
    if before.guardrails is not None and after.guardrails is not None:
        await _restore_guardrails(db, session, agent_id, before.guardrails, after.guardrails, principal_id)


async def _restore_guardrails(
    db,
    session: AsyncSession,
    agent_id: str,
    before: list[RetainedGuardrailInstance],
    after: list[RetainedGuardrailInstance],
    actor_user_id: str,
) -> None:
    """Return each guardrail instance the change added, removed or reconfigured to its retained state."""
    earlier = {instance.id: instance for instance in before}
    applied = {instance.id: instance for instance in after}
    for slug in sorted(earlier.keys() | applied.keys()):
        instance = earlier.get(slug)
        if instance == applied.get(slug):
            continue
        if instance is None:
            await GuardrailAssignmentStore(db).unassign_guardrail(agent_id, slug, session=session)
            continue
        if not await GuardrailAssignmentStore(db).assign_guardrail_in_session(
            session, agent_id, instance.guardrail_id, assigned_by=actor_user_id
        ):
            raise SourceChangeConflict(f"Guardrail '{slug}' can no longer be restored")
        await GuardrailAssignmentStore(db).update_agent_guardrail_instance_in_session(
            session,
            agent_id,
            slug,
            **instance.model_dump(exclude={"id", "guardrail_id"}),
            updated_by=actor_user_id,
        )


async def _restore_assignment_rows(session: AsyncSession, agent_id: str, rows: RetainedAssignmentRows) -> None:
    await session.execute(
        _RESTORE_TOOL_ROWS, {"agent_id": agent_id, "rows": json.dumps([row.model_dump() for row in rows.tools])}
    )
    for table, retained in (("agent_skills", rows.skills), ("agent_artifacts", rows.artifacts)):
        await session.execute(
            _RESTORE_RESOURCE_ROWS[table],
            {"agent_id": agent_id, "rows": json.dumps([row.model_dump() for row in retained])},
        )


async def apply_source_change(
    *,
    agent_id: str,
    expected_revision: int,
    request_id: UUID,
    request_sha256: str,
    settings: RetainedSourceSettings,
    block_ids: list[str] | None,
    block_mutations: list[JsonObject],
    source_fingerprint: str,
    evidence: AgentLabPromotionEvidence | EvaluationRunApplyEvidence,
    selected_tools: list[str] | None,
    skills: list[str] | None,
    artifacts: list[str] | None,
    setup_changes: PreparedChanges | None,
    principal: AuthenticatedPrincipal,
    tested_user_id: str,
    role: ExecutionType,
    recorded_definition: JsonObject | None = None,
    session: AsyncSession | None = None,
) -> AgentLabSourceChangeReceipt:
    """Apply a validated change to its source agent in one REPEATABLE READ transaction.

    ``evidence`` is the reviewed selection: an Agent Lab promotion or a scored evaluation-run candidate with its
    paired baseline. ``selected_tools``, ``skills`` and ``artifacts`` replace the source's assignments when they
    differ from them; ``None`` keeps an assignment kind unchanged. ``setup_changes`` then add and remove tools,
    skills, artifact types, knowledge bases and guardrails as the candidate's setup did, creating its unsaved skills
    as ``principal``'s. The before-state retains
    every assignment and guardrail instance, so :func:`rollback_source_change` restores them.
    With ``recorded_definition`` (an evaluation run's saved agent definition) the source must match it in everything
    a person can edit; otherwise its complete configuration must still hash to ``source_fingerprint``. The source
    is read as ``tested_user_id`` sees it, the user whose view of it was tested; ``principal`` is the actor.
    A selection the catalog no longer allows raises ``AgentConfigurationConflict`` from the assignment writer.

    A caller that passes ``session`` must hand over a transaction that has run no statement yet (the isolation
    level is set first), owns the commit, and invalidates the prompt block caches for ``block_ids`` after it
    commits. A serialization failure then propagates unchanged: the caller's transaction is aborted, so the
    replay recovery only runs for the transaction this function owns.
    """
    _require_actor(principal)
    if evidence.source_agent_id != agent_id:
        raise SourceChangeConflict("The validation belongs to another source agent")
    review_session_id, review_candidate_id, review_message_id = _review_identity(evidence)
    db = await get_database()
    try:
        async with write_scope(db, session) as write_session:
            await write_session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
            # REPEATABLE READ: this first read fixes the snapshot every later read in the transaction sees.
            current = (
                await write_session.execute(_SOURCE_STATE, {"id": agent_id, "user": tested_user_id})
            ).scalar_one()
            assignment_changes = _assignment_changes(
                current, tool_ids=selected_tools, skill_ids=skills, artifact_ids=artifacts
            )
            await lock_catalog_resource_assignments(write_session, **assignment_changes)
            agent = await _locked_agent(db, write_session, agent_id, principal)
            existing: Any = await write_session.scalar(
                select(AgentLabSourceChange).where(
                    AgentLabSourceChange.agent_id == agent_id, AgentLabSourceChange.request_id == str(request_id)
                )
            )
            if existing is not None:
                if existing.request_sha256 != request_sha256:
                    raise SourceChangeConflict("This request identity belongs to another source change")
                return source_change_receipt(existing)
            if agent.revision != expected_revision:
                raise SourceChangeConflict("The source version changed. Reload it before applying this improvement")
            if recorded_definition is not None:
                await require_person_editable_configuration(
                    agent_id, tested_user_id, recorded_definition, session=write_session
                )
            else:
                await require_configuration_fingerprint(
                    agent_id, tested_user_id, source_fingerprint, session=write_session
                )
            before, personal = await _state(write_session, agent, tested_user_id, role)
            if block_ids is None:  # No effective composition; _state rejects a missing shared one the same way.
                raise SourceChangeConflict("Save the source's prompt composition before applying a Lab change")
            _require_prompt_read(before, principal)
            if personal:
                raise SourceChangeConflict("Source apply requires the shared prompt composition; create a fork instead")
            frozen_before = await capture_configuration(agent_id, tested_user_id, session=write_session)
            prompt_service = await get_prompt_config_service()
            _, projected = await prompt_service.preview_tenant_prompt_state(
                agent_id=agent_id,
                agent_name=agent.name,
                role=role,
                block_ids=block_ids,
                block_mutations=block_mutations,
                session=write_session,
            )
            catalog = build_agent_prompt_block_catalog(
                agent_name=agent.name, owner_agent_id=agent_id, role=role, db_prompt_blocks=projected
            )
            snapshots = prompt_block_snapshots(catalog, block_ids)
            if block_mutations or block_ids != before.block_ids:
                mutated_names = {mutation["block_id"] for mutation in block_mutations}
                await PromptStore(db).seed_agent_prompt_snapshot_in_session(
                    write_session,
                    agent_id=agent_id,
                    block_ids=block_ids,
                    snapshot_blocks=[block for block in snapshots if block["block_id"] in mutated_names],
                    actor_user_id=principal.user_id,
                    configuration_source="tenant_custom",
                    replace_existing_composition=True,
                )
            if assignment_changes:
                await _replace_assignments(db, write_session, agent_id, assignment_changes)
            if setup_changes is not None:
                try:
                    await save_promoted_changes(db, write_session, agent_id, setup_changes, principal)
                except ValueError as exc:
                    raise SourceChangeConflict(str(exc)) from exc
            updated = await _write_settings(db, write_session, agent, settings, principal, restoring=False)
            after, _ = await _state(write_session, updated, tested_user_id, role)
            frozen_after = await capture_configuration(agent_id, tested_user_id, session=write_session)
            row = AgentLabSourceChange(
                id="lab_source_change_" + uuid4().hex,
                agent_id=agent_id,
                request_id=str(request_id),
                request_sha256=request_sha256,
                actor_user_id=principal.user_id,
                session_id=review_session_id,
                candidate_id=review_candidate_id,
                message_id=review_message_id,
                before_revision=expected_revision,
                after_revision=updated.revision,
                before_configuration=before.model_dump(mode="json"),
                after_configuration=after.model_dump(mode="json"),
                before_fingerprint=frozen_before.fingerprint,
                after_fingerprint=frozen_after.fingerprint,
                validation=evidence.model_dump(mode="json"),
                created_at=utc_now_aware(),
            )
            write_session.add(row)
            await record_catalog_mutation(
                write_session,
                principal,
                action="agent.lab_apply",
                kind="agent",
                resource_id=agent_id,
                before={"revision": expected_revision, "fingerprint": frozen_before.fingerprint},
                after={"revision": updated.revision, "fingerprint": frozen_after.fingerprint},
            )
            await write_session.flush()
            result = source_change_receipt(row)
    except DBAPIError as exc:
        if session is None and getattr(exc.orig, "sqlstate", None) == "40001":
            replay = await source_change_replay(agent_id, request_id, request_sha256, principal)
            if replay is not None:
                return replay
            raise SourceChangeConflict("The source changed concurrently; reload before applying it") from exc
        raise
    if session is None:
        await invalidate_prompt_block_caches(set(block_ids), tenant_name=principal.tenant_name)
    return result


async def _restore_prompts(
    db,
    write_session: AsyncSession,
    agent_id: str,
    before: RetainedSourceConfiguration,
    after: RetainedSourceConfiguration,
    principal: AuthenticatedPrincipal,
) -> set[str]:
    """Restore the retained composition and owned blocks; returns every block name whose caches must be dropped."""
    names = {block.block_id for block in before.owned_prompt_blocks}
    retiring: list[Any] = list(
        (
            await write_session.scalars(
                select(PromptBlock).where(
                    PromptBlock.owner_agent_id == agent_id,
                    PromptBlock.live(),
                    PromptBlock.name.not_in(names),
                )
            )
        ).all()
    )
    await persist_prompt_block_history(
        write_session, [capture_prompt_block_history(block, principal.user_id) for block in retiring]
    )
    for block in retiring:
        if not can_manage_catalog_owner(block.owner_scope, principal):
            raise PermissionError("The current scope cannot roll back this owned prompt block")
        retired_at = utc_now_aware()
        block.archived_at = retired_at
        block.revision += 1
        block.updated_at = retired_at
    await write_session.flush()
    previous_by_name = {block.block_id: block for block in after.owned_prompt_blocks}
    restoring_blocks = [block for block in before.owned_prompt_blocks if previous_by_name.get(block.block_id) != block]
    snapshots = [cast(Any, block.model_dump(exclude={"available"}, exclude_none=False)) for block in restoring_blocks]
    await PromptStore(db).seed_agent_prompt_snapshot_in_session(
        write_session,
        agent_id=agent_id,
        block_ids=before.block_ids,
        snapshot_blocks=snapshots,
        actor_user_id=principal.user_id,
        configuration_source=before.prompt_configuration_source,
        replace_existing_composition=True,
    )
    availability = {block.block_id: block.available for block in restoring_blocks}
    if availability:
        await write_session.execute(
            text("""UPDATE prompt_blocks p SET available=(v.value #>> '{}')::boolean
            FROM jsonb_each(CAST(:values AS jsonb)) v
            WHERE p.owner_agent_id=:id AND p.archived_at IS NULL AND p.name=v.key"""),
            {"id": agent_id, "values": json.dumps(availability)},
        )
    return names | {block.name for block in retiring}


async def _rollback_source_change(
    *,
    agent_id: str,
    change_id: str,
    request_id: UUID,
    expected_revision: int,
    principal: AuthenticatedPrincipal,
    session: AsyncSession | None = None,
):
    """Restore a source change's retained configuration in one REPEATABLE READ transaction.

    The source must still be at the applied revision, and a person must have left it as the change applied it. What
    the change altered returns to its earlier value; what a deploy added or refreshed since then stays.

    A joining caller hands over a transaction that has run no statement yet, owns the commit and invalidates the
    restored prompt blocks' caches after it commits; this function invalidates them only for its own transaction.
    """
    _require_actor(principal)
    db = await get_database()
    async with write_scope(db, session) as write_session:
        await write_session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
        retained = (
            await write_session.execute(
                select(AgentLabSourceChange.before_configuration, AgentLabSourceChange.after_configuration).where(
                    AgentLabSourceChange.id == change_id, AgentLabSourceChange.agent_id == agent_id
                )
            )
        ).one_or_none()
        if retained is not None:
            current_ids = (
                await write_session.execute(_SOURCE_STATE, {"id": agent_id, "user": principal.user_id})
            ).scalar_one()
            await lock_catalog_resource_assignments(
                write_session,
                **_restored_assignment_ids(current_ids, retained.before_configuration, retained.after_configuration),
            )
        agent = await _locked_agent(db, write_session, agent_id, principal)
        row: Any = await write_session.scalar(
            select(AgentLabSourceChange)
            .where(AgentLabSourceChange.id == change_id, AgentLabSourceChange.agent_id == agent_id)
            .with_for_update()
        )
        if row is None:
            raise SourceChangeConflict("The source-change receipt no longer exists")
        if row.rolled_back_at is not None:
            if row.rollback_request_id != str(request_id) or expected_revision != row.after_revision:
                raise SourceChangeConflict("This source change was already rolled back")
            return source_change_receipt(row)
        if agent.revision != expected_revision:
            raise SourceChangeConflict("The source changed. Review its current version before rolling back")
        before = RetainedSourceConfiguration.model_validate(row.before_configuration)
        after = RetainedSourceConfiguration.model_validate(row.after_configuration)
        _require_prompt_read(before, principal)
        _require_prompt_read(after, principal)
        role = ExecutionType(after.execution_role)
        actual, personal = await _state(write_session, agent, principal.user_id, role)
        if personal or not _keeps_applied_state(agent, row, actual, after):
            raise SourceChangeConflict("The source configuration changed since this improvement")
        current = await capture_configuration(agent_id, principal.user_id, session=write_session)
        # A composition that still follows the code's blocks was not altered by the change.
        follows_code = after.prompt_configuration_source == "system_default"
        restored_blocks = (
            set() if follows_code else await _restore_prompts(db, write_session, agent_id, before, after, principal)
        )
        await _restore_assignments(db, write_session, agent_id, actual, before, after, principal.user_id)
        settings = restored_settings(actual.settings, before, after)
        updated = await _write_settings(db, write_session, agent, settings, principal, restoring=True)
        stored: Any = await write_session.get(Agent, agent_id)
        metadata = dict(stored.extra_metadata or {})
        if before.system_overridden_fields is None:
            metadata.pop(SYSTEM_AGENT_OVERRIDDEN_FIELDS, None)
        else:
            metadata[SYSTEM_AGENT_OVERRIDDEN_FIELDS] = before.system_overridden_fields
        stored.extra_metadata = metadata
        row.rollback_request_id = str(request_id)
        row.rolled_back_by_user_id = principal.user_id
        row.rolled_back_at = utc_now_aware()
        row.rollback_revision = updated.revision
        await record_catalog_mutation(
            write_session,
            principal,
            action="agent.lab_rollback",
            kind="agent",
            resource_id=agent_id,
            before={"revision": agent.revision, "fingerprint": current.fingerprint},
            after={"revision": updated.revision, "restored_from_revision": row.before_revision},
        )
        await write_session.flush()
        block_ids = actual.block_ids if follows_code else before.block_ids
        # Check current scope/availability after replacing owned shadows; shared definitions are never restored.
        prompt_service = await get_prompt_config_service()
        _, readable = await prompt_service.preview_tenant_prompt_state(
            agent_id=agent_id,
            agent_name=agent.name,
            role=role,
            block_ids=block_ids,
            block_mutations=[],
            session=write_session,
        )
        prompt_block_snapshots(
            build_agent_prompt_block_catalog(
                agent_name=agent.name, owner_agent_id=agent_id, role=role, db_prompt_blocks=readable
            ),
            block_ids,
        )
        result = source_change_receipt(row)
    if session is None:
        await invalidate_prompt_block_caches(restored_blocks, tenant_name=principal.tenant_name)
    return result


async def rollback_source_change(
    *,
    agent_id: str,
    change_id: str,
    request_id: UUID,
    expected_revision: int,
    principal: AuthenticatedPrincipal,
) -> AgentLabSourceChangeReceipt:
    _require_actor(principal)

    async def completed():
        row = await get_source_change(agent_id, change_id, principal)
        if row is None or row.rolled_back_at is None:
            return None
        if row.rollback_request_id != str(request_id) or expected_revision != row.after_revision:
            raise SourceChangeConflict("This source change was already rolled back")
        await invalidate_prompt_block_caches(
            set(row.before_configuration["block_ids"]) | set(row.after_configuration["block_ids"]),
            tenant_name=principal.tenant_name,
        )
        return source_change_receipt(row)

    replay = await completed()
    if replay is not None:
        return replay
    try:
        return await _rollback_source_change(
            agent_id=agent_id,
            change_id=change_id,
            request_id=request_id,
            expected_revision=expected_revision,
            principal=principal,
        )
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) != "40001":
            raise
        replay = await completed()
        if replay is not None:
            return replay
        raise SourceChangeConflict("The source changed concurrently; review it before rolling back") from exc


# Columns that record who saved a row and when, or a row's random identity: a proposed row leaves them unset.
_UNPROPOSED_COLUMNS = {
    "agent_guardrails": ("instance_id", "created_by_user_id", "updated_by_user_id"),
}


async def saved_then_rolled_back(
    db: Any, agent_id: str, prepared: PreparedChanges, *, updated_by: str
) -> dict[str, AssignmentChange]:
    """Each assignment table's difference between the saved agent and the agent with the changes saved."""
    async with session_scope(db, None) as session:
        save = await session.begin_nested()
        try:
            changes = await save_changes(db, session, agent_id, prepared, updated_by=updated_by)
        finally:
            await save.rollback()
    return changes


async def save_changes(
    db: Any, session: AsyncSession, agent_id: str, prepared: PreparedChanges, *, updated_by: str
) -> dict[str, AssignmentChange]:
    """Save ``prepared`` on ``agent_id`` in ``session``; returns each assignment table's resulting difference.

    Unsaved skills are stored in place of their namesakes, and their rows are not part of the difference.
    """
    requested = prepared.requested
    before = {table: await live_rows(session, table, agent_id) for table in ASSIGNMENT_COLUMNS}
    await _save(db, session, agent_id, requested, prepared.guardrails, before, updated_by=updated_by)
    after = {table: await live_rows(session, table, agent_id) for table in ASSIGNMENT_COLUMNS}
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


async def save_promoted_changes(
    db: Any, session: AsyncSession, agent_id: str, prepared: PreparedChanges, principal: AuthenticatedPrincipal
) -> None:
    """Save a promoted candidate's ``prepared`` changes on ``agent_id`` in ``session`` as ``principal``.

    Each unsaved skill is first created in the tenant catalog as ``principal``'s own skill, then assigned with the
    saved ones it ran beside; a live skill already holding its name refuses the save.
    """
    created: list[str] = []
    for skill in prepared.requested.skills.unsaved:
        if await session.scalar(sa.select(SkillModel.id).where(SkillModel.name == skill.name, SkillModel.live())):
            raise ValueError(f"A skill named '{skill.name}' already exists; the candidate's skill cannot replace it")
        row = await ContentCatalogStore(db).create_db_skill(
            **skill.model_dump(mode="json"), created_by_user_id=principal.user_id, session=session
        )
        await record_catalog_mutation(
            session,
            principal,
            action="skill.create",
            kind="skill",
            resource_id=row["id"],
            before=None,
            after=skill.model_dump(mode="json"),
            skill_text_flags=skill_review_flags((skill.description, skill.body, *skill.files.values())),
        )
        created.append(row["id"])
    skills = prepared.requested.skills
    saved_skills = SkillChange(add=[*skills.add, *created], remove=skills.remove)
    await save_changes(
        db,
        session,
        agent_id,
        replace(prepared, requested=prepared.requested.model_copy(update={"skills": saved_skills})),
        updated_by=principal.user_id,
    )


async def live_rows(session: AsyncSession, table: str, agent_id: str) -> dict[str, JsonObject]:
    """The agent's live assignments of live resources, by resource id."""
    column = ASSIGNMENT_COLUMNS[table]
    excluded = ", ".join(
        f"'{name}'" for name in ("agent_id", "created_at", "updated_at", *_UNPROPOSED_COLUMNS.get(table, ()))
    )
    live_skill = "AND EXISTS (SELECT 1 FROM skills s WHERE s.id = a.skill_id AND s.archived_at IS NULL)"
    rows = await session.execute(
        sa.text(
            f"SELECT a.{column}::text, to_jsonb(a) - ARRAY[{excluded}] FROM {table} a "  # noqa: S608  # QRY-5[fixed-identifier]: table, column and excluded names are module literals
            f"WHERE a.agent_id = :agent_id AND a.archived_at IS NULL {live_skill if table == 'agent_skills' else ''} "
            f"ORDER BY a.{column}"
        ),
        {"agent_id": agent_id},
    )
    return dict(rows.tuples().all())


async def _save(
    db: Any,
    session: AsyncSession,
    agent_id: str,
    requested: ResourceChanges,
    guardrails: tuple[PreparedGuardrailAssignment, ...],
    before: dict[str, dict[str, JsonObject]],
    *,
    updated_by: str,
) -> None:
    """Remove then add, tools last so required ones are already known, and guardrails as their route saves them."""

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
    catalog = AgentCatalogStore(db)
    await detach("skills", "agent_skills", requested.skills, catalog.unassign_skill)
    for skill in requested.skills.unsaved:
        await _save_skill(session, agent_id, skill)
    await attach("skill", [*requested.skills.add, *(unsaved_skill_id(agent_id, s) for s in requested.skills.unsaved)])
    await detach("artifact types", "agent_artifacts", requested.artifact_types, catalog.unassign_artifact)
    await attach("artifact", requested.artifact_types.add)
    await detach("knowledge bases", "agent_knowledge_bases", requested.knowledge_bases, catalog.unassign_knowledge_base)
    await attach("knowledge_base", requested.knowledge_bases.add)
    for tool_id in requested.tools.add:
        await catalog.assign_tool_to_agent(agent_id, tool_id, session=session)
    await detach("tools", "agent_tools", requested.tools, catalog.unassign_tool_from_agent)
    await _save_guardrails(db, session, agent_id, requested, guardrails, updated_by=updated_by)


async def prepare_changes(agent_id: str, requested: ResourceChanges) -> PreparedChanges:
    """Validate the guardrails ``requested`` assigns to ``agent_id``, as the agent guardrail route does, before any
    transaction opens: a changed LLM model or policy is probed. A fork prepares against its source, whose guardrail
    instances it copies."""
    prepared = []
    for assignment in requested.guardrails.assign:
        submitted = assignment.settings
        settings = (
            None
            if submitted is None
            else GuardrailInstanceSettings(
                policy=submitted.policy,
                replacement_message=submitted.replacement_message,
                model=submitted.model,
                config=dict(submitted.config),
                cadence=cast(GuardrailCadence, submitted.cadence),
                check_every_n_messages=submitted.check_every_n_messages,
                on_violation=cast(GuardrailViolationAction, submitted.on_violation),
            )
        )
        try:
            prepared.append(await prepare_agent_guardrail(agent_id, assignment.id, settings=settings))
        except GuardrailNotFoundError as exc:
            raise ValueError(f"Guardrail '{assignment.id}' not found") from exc
        except (GuardrailUnavailableError, GuardrailInvalidError) as exc:
            raise ValueError(f"Guardrail '{assignment.id}': {exc}") from exc
    return PreparedChanges(requested=requested, guardrails=tuple(prepared))


async def _save_guardrails(
    db: Any,
    session: AsyncSession,
    agent_id: str,
    requested: ResourceChanges,
    guardrails: tuple[PreparedGuardrailAssignment, ...],
    *,
    updated_by: str,
) -> None:
    for slug in requested.guardrails.remove:
        if not await GuardrailAssignmentStore(db).unassign_guardrail(agent_id, slug, session=session):
            raise ValueError(f"Cannot remove guardrails the agent does not have: ['{slug}']")
    for prepared in guardrails:
        try:
            await write_agent_guardrail(session, agent_id, prepared, updated_by=updated_by)
        except GuardrailUnavailableError as exc:
            raise ValueError(f"Guardrail '{prepared.slug}': {exc}") from exc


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
