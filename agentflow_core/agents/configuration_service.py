"""Sub-agent relationships, configuration, and resource assignments."""

from dataclasses import dataclass
import json
from typing import Any, cast
import uuid

import sqlalchemy as sa
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.agent_configuration_errors import (
    AgentConfigurationConflict,
    AgentConfigurationTargetMissing,
    AgentNotAssignableError,
)
from agentflow_core.agent_tool_requirements import sync_agent_tool_requirements
from agentflow_core.agents.agent_factory import AgentFactory
from agentflow_core.agents.agent_lab_source_changes import PreparedChanges, save_promoted_changes
from agentflow_core.agents.assignment_approval import require_approval_overrides_within_policy
from agentflow_core.agents.resource_drafts import ResourceDraftCreation
from agentflow_core.audit.catalog_audit_service import record_catalog_mutation
from agentflow_core.catalog import evaluation_config_integrity
from agentflow_core.catalog.agent_catalog_access import (
    require_agent_catalog_read_access,
    require_agent_resource_visibility,
    require_configurable_agents,
)
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore, lock_agent_model_policy_in_session
from agentflow_core.catalog.agent_resource_tool_requirements import (
    InvalidToolAssignmentsError,
    lock_catalog_resource_assignments,
    validate_tool_assignment_ids,
)
from agentflow_core.catalog.evaluation_config_integrity import (
    capture_configuration,
    require_person_editable_configuration,
)
from agentflow_core.catalog.execution_locks import relationship_lock_key
from agentflow_core.catalog.guardrail_assignments import GuardrailAssignmentStore
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.catalog_exposure import is_artifact_exposed_in_catalog, is_tool_exposed_in_catalog
from agentflow_core.config.agent_execution import DEFAULT_MAX_TURNS
from agentflow_core.config.agent_identity import is_main_agent
from agentflow_core.database._sqlstate import constraint_name
from agentflow_core.database.agent_definition_history import (
    AGENT_NULLABLE_DEFINITION_FIELDS,
    AgentDefinitionRevisionConflict,
)
from agentflow_core.database.catalog_locks import acquire_locks, agent_lock_key
from agentflow_core.database.connection import get_database, resolved_tenant_name
from agentflow_core.database.migration_models import (
    Agent as AgentModel,
    AgentGuardrails,
    AgentSubagents,
    ArtifactModel,
    SkillModel,
    ToolModel,
)
from agentflow_core.database.prompt_store import PromptStore
from agentflow_core.execution_contract import ExecutionType
from agentflow_core.guardrails.catalog_store import GuardrailCatalogStore
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.knowledge.kb_retrieval_options import KBRetrievalOptions
from agentflow_core.knowledge.knowledge_base_assignments import (
    KnowledgeBaseAssignmentAuthorizer,
    validate_knowledge_base_ids,
)
from agentflow_core.llm.llm_config import build_llm_config
from agentflow_core.memory_policy import MemoryPolicy
from agentflow_core.mentions.assignments import AGENT_MENTION_TYPE_KEYS_METADATA_KEY
from agentflow_core.models.agent_models import (
    DEFAULT_KEEP_MESSAGES,
    SYSTEM_AGENT_EDITABLE_METADATA,
    TENANT_CONFIGURABLE_LLM_METADATA_KEY,
    AgentConfig,
)
from agentflow_core.models.prompt_chips import PromptChip
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.personalization import DEFAULT_SUB_AGENT_VERBOSITY
from agentflow_core.prompts.catalog import (
    default_prompt_block_ids,
    prompt_block_snapshots,
)
from agentflow_core.prompts.catalog_projection import load_agent_prompt_block_catalog
from agentflow_core.prompts.prompt_config_service import (
    get_prompt_config_service,
    invalidate_prompt_block_caches,
    require_prompt_cache_tenant_name,
)
from agentflow_core.scoping.resource_binding_writes import delete_agent_bindings_in_session
from agentflow_core.settings.tenant_config_service import invalidate_tenant_cache, set_agent_display_name_override
from agentflow_core.tools.assignment import USER_ASSIGNMENT_SOURCE, ToolAssignmentOverrides
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.utils.db_session import session_scope, write_scope
from agentflow_core.utils.invariants import present
from agentflow_core.utils.json_types import JsonObject
from agentflow_core.utils.prompt_errors import PromptBlockContractError

# Workspace-created agents compose their prompt in the sub-agent role, whatever agent they were cloned from.
CREATED_AGENT_PROMPT_ROLE = ExecutionType.SUB_AGENT

logger = get_logger()


class InvalidPromptCompositionError(ValueError):
    """A create-time prompt-block composition is malformed or references unknown blocks."""


async def _apply_prompt_composition_in_session(
    session: AsyncSession,
    *,
    agent_id: str,
    agent_name: str,
    actor_user_id: str,
    block_ids: list[str],
    block_mutations: list[dict[str, Any]],
    source_agent: AgentConfig | None = None,
) -> set[str]:
    """Persist and snapshot a customized composition inside agent creation."""
    mutation_ids = {mutation["block_id"] for mutation in block_mutations}
    unselected_ids = mutation_ids - set(block_ids)
    if unselected_ids:
        raise InvalidPromptCompositionError(
            f"Created prompt blocks must be selected in block_ids: {sorted(unselected_ids)}"
        )
    prompt_config_service = await get_prompt_config_service()
    try:
        projected_config, projected_rows = await prompt_config_service.preview_tenant_prompt_state(
            agent_id=present(source_agent.id, "a stored agent has an ID") if source_agent is not None else agent_id,
            agent_name=source_agent.name if source_agent is not None else agent_name,
            role=CREATED_AGENT_PROMPT_ROLE,
            block_ids=block_ids,
            block_mutations=block_mutations,
            session=session,
        )
    except (ValueError, PromptBlockContractError) as exc:
        raise InvalidPromptCompositionError(str(exc)) from exc
    catalog = await load_agent_prompt_block_catalog(
        source_agent.name if source_agent is not None else agent_name,
        owner_agent_id=source_agent.id if source_agent is not None else agent_id,
        role=CREATED_AGENT_PROMPT_ROLE.value,
        rows=projected_rows,
    )
    selected_block_ids = projected_config["block_ids"]
    try:
        snapshot_blocks = prompt_block_snapshots(catalog, selected_block_ids)
        db = await get_database()
        await PromptStore(db).seed_agent_prompt_snapshot_in_session(
            session,
            agent_id=agent_id,
            block_ids=selected_block_ids,
            snapshot_blocks=snapshot_blocks,
            actor_user_id=actor_user_id,
            configuration_source="tenant_custom",
        )
    except (ValueError, PromptBlockContractError) as exc:
        raise InvalidPromptCompositionError(str(exc)) from exc
    return {block["block_id"] for block in snapshot_blocks}


def _parse_catalog_resource_ids(raw_ids: list[str] | None, label: str) -> tuple[list[str], list[uuid.UUID]]:
    if raw_ids is None:
        return [], []
    if not isinstance(raw_ids, list):
        raise AgentConfigurationConflict(f"{label.capitalize()} ids must be a list")
    if not raw_ids:
        return [], []

    validated_ids: list[str] = []
    seen: set[str] = set()
    uuid_ids: list[uuid.UUID] = []
    for raw_id in raw_ids:
        if not isinstance(raw_id, str):
            raise AgentConfigurationConflict(f"{label.capitalize()} ids must be strings")
        try:
            parsed = uuid.UUID(raw_id)
        except ValueError as exc:
            raise AgentConfigurationConflict(f"Invalid {label} id: {raw_id}") from exc

        resource_id = str(parsed)
        if raw_id != resource_id:
            raise AgentConfigurationConflict(f"{label.capitalize()} id must use canonical UUID form: {raw_id}")
        if resource_id in seen:
            raise AgentConfigurationConflict(f"Duplicate {label} id: {resource_id}")
        seen.add(resource_id)
        validated_ids.append(resource_id)
        uuid_ids.append(parsed)

    return validated_ids, uuid_ids


async def _validate_catalog_resource_ids(
    db: Any, raw_ids: list[str] | None, model: Any, label: str, *, session: AsyncSession | None = None
) -> list[str]:
    """Validate exact, unique, active catalog UUIDs before assignment."""
    validated_ids, uuid_ids = _parse_catalog_resource_ids(raw_ids, label)
    if not validated_ids:
        return []

    async with session_scope(db, session) as scoped:
        rows = await scoped.execute(
            sa.select(model.id).where(
                model.id.in_(uuid_ids),
                model.live(),
            )
        )
        existing = {str(resource_id) for resource_id in rows.scalars().all()}

    missing = [resource_id for resource_id in validated_ids if resource_id not in existing]
    if missing:
        raise AgentConfigurationConflict(f"{label.capitalize()} ids not found or inactive: {', '.join(missing)}")

    return validated_ids


async def validate_skill_ids(db: Any, skill_ids: list[str] | None) -> list[str]:
    return await _validate_catalog_resource_ids(db, skill_ids, SkillModel, "skill")


async def validate_guardrail_ids(db: Any, guardrail_ids: list[str]) -> list[str]:
    """Resolve a new agent's guardrail slugs to catalog UUIDs; each must be available. An empty list assigns none."""
    if len(guardrail_ids) != len(set(guardrail_ids)):
        raise AgentConfigurationConflict("Guardrail ids cannot contain duplicate values")
    if not guardrail_ids:
        return []
    catalog = {row["slug"]: row for row in await GuardrailCatalogStore(db).list_active_db_guardrails()}
    resolved: list[str] = []
    for slug in guardrail_ids:
        row = catalog.get(slug)
        if row is None:
            raise AgentConfigurationConflict(f"Guardrail '{slug}' not found")
        if not row["available"]:
            raise AgentConfigurationConflict(f"Guardrail '{slug}' is unavailable and cannot be assigned to this agent")
        resolved.append(str(row["id"]))
    return resolved


async def validate_artifact_ids(
    db: Any,
    artifact_ids: list[str] | None,
    *,
    agent_id: str | None = None,
    clone_source_agent_id: str | None = None,
    session: AsyncSession | None = None,
) -> list[str]:
    """Retain assigned unavailable artifacts on edits; clones inherit only selected active resources."""
    if agent_id is not None and clone_source_agent_id is not None:
        raise ValueError("Artifact validation requires either an edit target or a clone source")
    validated_ids, uuid_ids = _parse_catalog_resource_ids(artifact_ids, "artifact")
    assignment_owner_id = agent_id if clone_source_agent_id is None else clone_source_agent_id
    if not validated_ids and agent_id is None:
        return []

    async with session_scope(db, session) as scoped:
        if assignment_owner_id is None:
            rows = await scoped.execute(
                select(ArtifactModel.id, ArtifactModel.name, ArtifactModel.available).where(
                    ArtifactModel.id.in_(uuid_ids),
                    ArtifactModel.live(),
                    ArtifactModel.available.is_(True),
                )
            )
        else:
            rows = await scoped.execute(
                text("""
                    SELECT
                        a.id::text AS id,
                        a.name,
                        a.available,
                        EXISTS (
                            SELECT 1 FROM agent_artifacts existing
                            WHERE existing.agent_id = :agent_id
                              AND existing.artifact_id = a.id
                              AND existing.archived_at IS NULL
                        ) AS actively_assigned
                    FROM artifacts a
                    WHERE a.archived_at IS NULL
                      AND (
                          a.id = ANY(CAST(:artifact_ids AS uuid[]))
                          OR EXISTS (
                              SELECT 1 FROM agent_artifacts hidden_existing
                              WHERE hidden_existing.agent_id = :agent_id
                                AND hidden_existing.artifact_id = a.id
                                AND hidden_existing.archived_at IS NULL
                          )
                      )
                """),
                {"artifact_ids": validated_ids, "agent_id": assignment_owner_id},
            )
        artifact_rows = rows.fetchall()

    requested = set(validated_ids)
    existing: set[str] = set()
    preserved_hidden_ids: list[str] = []
    for row in artifact_rows:
        resource_id = str(row.id)
        exposed = is_artifact_exposed_in_catalog(str(row.name))
        actively_assigned = bool(getattr(row, "actively_assigned", False))
        retained_on_edit = agent_id is not None and actively_assigned
        if resource_id in requested and (bool(row.available) or retained_on_edit) and (exposed or actively_assigned):
            existing.add(resource_id)
        if agent_id is not None and actively_assigned and not exposed:
            preserved_hidden_ids.append(resource_id)

    missing = [resource_id for resource_id in validated_ids if resource_id not in existing]
    if missing:
        raise AgentConfigurationConflict(f"Artifact ids not found, inactive, or unavailable: {', '.join(missing)}")
    return [
        *validated_ids,
        *(resource_id for resource_id in sorted(preserved_hidden_ids) if resource_id not in requested),
    ]


async def validate_tool_ids(
    db: Any,
    tool_ids: list[str] | None,
    *,
    agent_id: str | None = None,
    clone_source_agent_id: str | None = None,
    session: AsyncSession | None = None,
) -> list[str]:
    """Validate exact, unique tool catalog IDs.

    A tool id is accepted when it is an available, unarchived catalog tool, or — when ``agent_id``
    is given — when that agent already carries an assignment row for it. The latter
    lets an assigned-but-catalog-disabled tool survive a hydrate -> save round-trip;
    genuinely unknown or never-assigned inactive ids still fail loudly.

    Clones may select active catalog-hidden tools assigned to their source,
    but never inherit unavailable tools or re-add unselected hidden tools.
    """
    if agent_id is not None and clone_source_agent_id is not None:
        raise ValueError("Tool validation requires either an edit target or a clone source")
    if tool_ids is None:
        tool_ids = []
    assignment_owner_id = agent_id if clone_source_agent_id is None else clone_source_agent_id
    if not tool_ids and agent_id is None:
        return []

    canonical_ids = validate_tool_assignment_ids(tool_ids)
    parsed_ids = [uuid.UUID(tool_id) for tool_id in canonical_ids]

    async with session_scope(db, session) as scoped:
        if assignment_owner_id is None:
            rows = await scoped.execute(
                select(ToolModel.id, ToolModel.name).where(
                    ToolModel.id.in_(parsed_ids), ToolModel.available.is_(True), ToolModel.archived_at.is_(None)
                )
            )
        else:
            rows = await scoped.execute(
                text("""
                    SELECT
                        t.id::text AS id,
                        t.name,
                        (t.available = true AND t.archived_at IS NULL) AS in_use,
                        EXISTS (
                            SELECT 1 FROM agent_tools existing
                            WHERE existing.agent_id = :agent_id AND existing.tool_id = t.id
                        ) AS already_assigned,
                        EXISTS (
                            SELECT 1 FROM agent_tools active_existing
                            WHERE active_existing.agent_id = :agent_id
                              AND active_existing.tool_id = t.id
                              AND active_existing.archived_at IS NULL
                        ) AS actively_assigned
                    FROM tools t
                    WHERE t.id = ANY(CAST(:tool_ids AS uuid[]))
                       OR EXISTS (
                            SELECT 1 FROM agent_tools hidden_existing
                            WHERE hidden_existing.agent_id = :agent_id
                              AND hidden_existing.tool_id = t.id
                              AND hidden_existing.archived_at IS NULL
                      )
                """),
                {"tool_ids": canonical_ids, "agent_id": assignment_owner_id},
            )
        tool_rows = rows.fetchall()

    requested = set(canonical_ids)
    existing_ids: set[str] = set()
    preserved_hidden_ids: list[str] = []
    for row in tool_rows:
        tool_id = str(row.id)
        exposed = is_tool_exposed_in_catalog(str(row.name))
        already_assigned = bool(getattr(row, "already_assigned", False))
        actively_assigned = bool(getattr(row, "actively_assigned", False))
        in_use = bool(getattr(row, "in_use", True))
        retained_on_edit = agent_id is not None and already_assigned
        if tool_id in requested and (in_use or retained_on_edit) and (exposed or actively_assigned):
            existing_ids.add(tool_id)
        if agent_id is not None and actively_assigned and not exposed:
            preserved_hidden_ids.append(tool_id)

    missing = [tool_id for tool_id in canonical_ids if tool_id not in existing_ids]
    if missing:
        raise InvalidToolAssignmentsError(f"Tool ids not found or inactive: {', '.join(missing)}")
    return [*canonical_ids, *(tool_id for tool_id in sorted(preserved_hidden_ids) if tool_id not in requested)]


def validate_tool_approval_overrides(
    overrides: dict[str, bool] | None,
) -> dict[str, bool] | None:
    """Validate override identifiers and values before the assignment write."""
    if overrides is None:
        return None
    for tool_id, require_approval in overrides.items():
        try:
            canonical_id = str(uuid.UUID(tool_id))
        except ValueError as exc:
            raise InvalidToolAssignmentsError("tool_approval_overrides keys must be canonical tool UUIDs") from exc
        if tool_id != canonical_id:
            raise InvalidToolAssignmentsError("tool_approval_overrides keys must use canonical UUID form")
        if not isinstance(require_approval, bool):
            raise InvalidToolAssignmentsError(f"tool_approval_overrides.{tool_id} must be a boolean")
    return dict(overrides)


def _require_supported_clone_implementation(source_agent: AgentConfig) -> None:
    if not source_agent.is_system_agent:
        return
    implementation = AgentFactory.list_implementations().get(source_agent.name)
    # A subclass can introduce code-only behavior, so it must opt in itself.
    if implementation is None or vars(implementation).get("configuration_cloneable") is not True:
        raise AgentConfigurationConflict(
            "This agent uses a custom code implementation that cannot be preserved in a new agent. "
            "Use a configuration-based agent for this improvement workflow."
        )


async def _require_unchanged_clone_source(
    session: AsyncSession, source: AgentConfig, user_id: str, fingerprint: str | None, definition: JsonObject | None
) -> None:

    source_id = present(source.id, "a stored agent has an ID")
    if definition is not None:
        await require_person_editable_configuration(source_id, user_id, definition, session=session)
    else:
        await evaluation_config_integrity.require_configuration_fingerprint(
            source_id, user_id, fingerprint, session=session
        )


async def _copy_source_configuration_in_session(session: AsyncSession, *, source_agent_id: str, agent_id: str) -> int:
    """Copy assignment settings without adding resources excluded by the candidate."""
    await session.execute(
        text("""
        UPDATE agent_tools AS target SET config = source.config || target.config
        FROM agent_tools AS source
        WHERE target.agent_id = :agent_id AND source.agent_id = :source_agent_id
          AND target.tool_id = source.tool_id AND target.archived_at IS NULL AND source.archived_at IS NULL
    """),
        {"agent_id": agent_id, "source_agent_id": source_agent_id},
    )
    # The clone holds each of the source's active guardrail instances with its evaluated settings, under a new
    # instance identity, whether or not the guardrail is still available for new assignments.
    fields = [
        column.name
        for column in AgentGuardrails.__table__.columns
        if column.name
        not in {
            "agent_id",
            "instance_id",
            "created_by_user_id",
            "updated_by_user_id",
            "created_at",
            "updated_at",
            "assignment_source",
            # The link lifecycle: the clone's instance is a new live row, whatever the source's lifecycle columns.
            "archived_at",
            "is_active",
        }
    ]
    # Identifiers come exclusively from the schema, never user input.
    await session.execute(
        text(f"""
        INSERT INTO agent_guardrails (agent_id, instance_id, assignment_source, {", ".join(fields)})
        SELECT CAST(:agent_id AS varchar(255)), gen_random_uuid(), :assignment_source,
               {", ".join(f"source.{field}" for field in fields)}
        FROM agent_guardrails AS source
        JOIN guardrails AS catalog ON catalog.id = source.guardrail_id AND catalog.archived_at IS NULL
        WHERE source.agent_id = :source_agent_id AND source.archived_at IS NULL
        FOR SHARE OF catalog
        ON CONFLICT (agent_id, guardrail_id) DO UPDATE SET
            {", ".join(f"{field} = EXCLUDED.{field}" for field in fields if field != "guardrail_id")}
    """),  # noqa: S608  # QRY-5[fixed-identifier]: `fields` = AgentGuardrails.__table__ column names minus the fixed exclusion set
        {"agent_id": agent_id, "source_agent_id": source_agent_id, "assignment_source": USER_ASSIGNMENT_SOURCE},
    )
    result = await session.execute(
        text("""
        INSERT INTO agent_subagents (parent_id, child_id, config)
        SELECT CAST(:agent_id AS varchar(255)), child_id, config FROM agent_subagents
        WHERE parent_id = :source_agent_id AND archived_at IS NULL AND child_id <> :agent_id
        RETURNING child_id
    """),
        {"agent_id": agent_id, "source_agent_id": source_agent_id},
    )
    child_count = len(result.scalars().all())
    await session.execute(sa.update(AgentModel).where(AgentModel.id == agent_id).values(sub_agent_count=child_count))
    return child_count


# Tenant-owned settings of a code-defined agent; the rest of its configuration is code-managed.
_BUNDLED_AGENT_CONFIGURATION_FIELDS = (
    frozenset(
        {
            "additional_context",
            "available",
            "description",
            "icon",
            "kb_retrieval_options",
            "llm_config",
            "max_turns",
            "memory_policy",
            "prompt_chips",
            "style",
            "verbosity",
            "voice",
        }
    )
    | SYSTEM_AGENT_EDITABLE_METADATA
)


def _require_agent_audit_actor(principal: AuthenticatedPrincipal | None, *, user_id: str | None = None) -> None:
    if principal is not None and (
        principal.tenant_name != resolved_tenant_name() or (user_id is not None and principal.user_id != user_id)
    ):
        raise ValueError("Agent audit actor does not match the authenticated tenant and writer")


class AgentConfigurationService:
    """Service for managing sub-agents."""

    @staticmethod
    async def create_agent(
        user_id: str,
        name: str,
        description: str,
        *,
        parent_ids: list[str],
        tool_ids: list[str],
        kb_ids: list[str],
        skill_ids: list[str],
        artifact_ids: list[str],
        guardrail_ids: list[str],
        mention_type_keys: list[str] | None = None,
        label: str | None = None,
        llm_config: dict[str, Any] | None = None,
        memory_policy: MemoryPolicy | None = None,
        icon: str | None = None,
        icon_color: str | None = None,
        animation_type: str | None = None,
        kb_retrieval_options: KBRetrievalOptions | None = None,
        sub_agent_assignment_overrides: dict[str, ToolAssignmentOverrides] | None = None,
        available: bool = True,
        voice: str | None = None,
        style: str | None = None,
        verbosity: str | None = None,
        max_turns: int | None = None,
        keep_messages: int = DEFAULT_KEEP_MESSAGES,
        additional_context: dict[str, Any] | None = None,
        sub_agent_ids: list[str] | None = None,
        tool_assignment_overrides: dict[str, ToolAssignmentOverrides] | None = None,
        expected_tool_ids: list[str] | None = None,
        prior_disabled_tool_ids: list[str] | None = None,
        prompt_chips: list[PromptChip] | None = None,
        tool_approval_overrides: dict[str, bool] | None = None,
        block_ids: list[str] | None = None,
        block_mutations: list[dict[str, Any]] | None = None,
        authorize_kb_assignment: KnowledgeBaseAssignmentAuthorizer | None = None,
        creation_metadata: dict[str, Any] | None = None,
        clone_source_agent_id: str | None = None,
        clone_source_config_fingerprint: str | None = None,
        clone_source_definition: JsonObject | None = None,
        clone_source_user_id: str | None = None,
        clone_resource_changes: PreparedChanges | None = None,
        record_initial_configuration: bool = False,
        audit_principal: AuthenticatedPrincipal | None = None,
        draft_creation: ResourceDraftCreation | None = None,
    ) -> AgentConfig:
        """Create a tenant agent; ``parent_ids`` are the agents it is assigned to as a sub-agent.

        The agent holds exactly the guardrails in ``guardrail_ids`` (a clone also copies its source's instances).
        ``block_ids=None`` snapshots the default prompt composition, and ``mention_type_keys=None`` leaves the agent
        on every available mention type.

        A clone's source must be unchanged: with ``clone_source_definition`` (an evaluation run's saved definition) in
        everything a person can edit, otherwise its complete configuration must hash to
        ``clone_source_config_fingerprint``. Both are read as ``clone_source_user_id`` sees the source, the user whose
        view was tested. ``clone_resource_changes``, prepared against the source, are then saved on the clone, as
        ``audit_principal``, in its transaction.
        """
        return await _AgentCreation(
            user_id=user_id,
            name=name,
            description=description,
            parent_ids=parent_ids,
            tool_ids=tool_ids,
            kb_ids=kb_ids,
            skill_ids=skill_ids,
            artifact_ids=artifact_ids,
            guardrail_ids=guardrail_ids,
            mention_type_keys=mention_type_keys,
            label=label,
            llm_config=llm_config,
            memory_policy=memory_policy,
            icon=icon,
            icon_color=icon_color,
            animation_type=animation_type,
            kb_retrieval_options=kb_retrieval_options,
            sub_agent_assignment_overrides=sub_agent_assignment_overrides or {},
            available=available,
            voice=voice,
            style=style,
            verbosity=verbosity,
            max_turns=max_turns,
            keep_messages=keep_messages,
            additional_context=additional_context,
            sub_agent_ids=sub_agent_ids,
            tool_assignment_overrides=tool_assignment_overrides,
            expected_tool_ids=expected_tool_ids,
            prior_disabled_tool_ids=prior_disabled_tool_ids,
            prompt_chips=prompt_chips,
            tool_approval_overrides=tool_approval_overrides,
            block_ids=block_ids,
            block_mutations=block_mutations,
            authorize_kb_assignment=authorize_kb_assignment,
            creation_metadata=creation_metadata,
            clone_source_agent_id=clone_source_agent_id,
            clone_source_config_fingerprint=clone_source_config_fingerprint,
            clone_source_definition=clone_source_definition,
            clone_source_user_id=clone_source_user_id,
            clone_resource_changes=clone_resource_changes,
            record_initial_configuration=record_initial_configuration,
            audit_principal=audit_principal,
            draft_creation=draft_creation,
        ).execute()

    @staticmethod
    async def update_agent(
        agent_id: str,
        updates: dict[str, Any],
        *,
        expected_revision: int | None = None,
        audit_principal: AuthenticatedPrincipal | None = None,
        restored_from_revision: int | None = None,
        clear_definition_fields: frozenset[str] = frozenset(),
    ) -> AgentConfig | None:
        """Apply a partial agent update; resource assignments change only through their assignment routes.

        A bundled agent's registration name is stable; admins can set its display name separately.
        """
        _require_agent_audit_actor(audit_principal)
        db = await get_database()
        agent = await AgentDefinitionStore(db).get_agent(agent_id)
        if not agent:
            return None

        updates = dict(updates)
        identity_changed = "display_name_override" in updates
        identity_value = updates.pop("display_name_override", None)
        if identity_changed and audit_principal is None:
            raise ValueError("Agent display-name edits require an authenticated audit actor")
        if clear_definition_fields - AGENT_NULLABLE_DEFINITION_FIELDS:
            raise ValueError("Only nullable authored definition fields can be cleared")
        if clear_definition_fields and (agent.is_system_agent or restored_from_revision is None):
            raise PermissionError("Definition replacement is limited to authored-agent history restores")
        updates.update(dict.fromkeys(clear_definition_fields))
        if updates.get("available") is False and is_main_agent(agent):
            raise AgentConfigurationConflict(f"{agent.name} is always available")

        if agent.is_system_agent:
            if "name" in updates:
                raise PermissionError("Use the display name to rename a bundled agent")
            internal_fields = sorted(updates.keys() - _BUNDLED_AGENT_CONFIGURATION_FIELDS)
            if internal_fields:
                raise PermissionError(f"Cannot edit bundled agent internal fields: {', '.join(internal_fields)}")

        metadata = {key: updates.pop(key) for key in SYSTEM_AGENT_EDITABLE_METADATA if key in updates}
        if "label" in metadata and not metadata["label"]:
            metadata["label"] = None

        # Boundary (QRY-1): caches are invalidated only after this transaction commits.
        async with session_scope(db, None) as session:
            if "llm_config" in updates:
                await lock_agent_model_policy_in_session(session)
            await acquire_locks(session, [agent_lock_key(agent_id)])
            locked = await AgentDefinitionStore(db).get_agent(agent_id, session=session, for_update=True)
            if locked is None or not locked.is_active:
                raise LookupError(f"Agent '{agent_id}' no longer exists")
            if locked.is_system_agent != agent.is_system_agent:
                raise AgentConfigurationConflict("Agent ownership changed; reload before saving")
            agent = locked
            if expected_revision is not None and agent.revision != expected_revision:
                raise AgentDefinitionRevisionConflict(agent.revision)
            if updates or metadata:
                updated = await AgentCatalogStore(db).update_agent_configuration_in_session(
                    session,
                    agent_id,
                    updates,
                    metadata_patch=metadata,
                    admin_settings_update=True,
                    expected_revision=expected_revision,
                    actor_user_id=audit_principal.user_id if audit_principal else None,
                )
            else:
                updated = agent
            if updated is None:
                raise LookupError(f"Agent '{agent_id}' no longer exists")
            if audit_principal is not None and (updates or metadata):
                await record_catalog_mutation(
                    session,
                    audit_principal,
                    action="agent.restore" if restored_from_revision is not None else "agent.update",
                    kind="agent",
                    resource_id=agent_id,
                    before=agent.model_dump(mode="json"),
                    after=updated.model_dump(mode="json"),
                    restored_from_revision=restored_from_revision,
                )
            if identity_changed and audit_principal is not None:
                await set_agent_display_name_override(
                    agent.name,
                    identity_value,
                    updated_by=audit_principal.user_id,
                    session=session,
                    audit_principal=audit_principal,
                    agent_id=agent_id,
                )
            await session.commit()

        if identity_changed:
            invalidate_tenant_cache()
        logger.info(f"Updated agent '{agent.name}' (ID: {agent_id})")
        return updated

    @staticmethod
    async def delete_agent(
        agent_id: str, *, audit_principal: AuthenticatedPrincipal | None = None, session: AsyncSession | None = None
    ) -> bool:
        """Delete a tenant agent and refresh its parents' sub-agent counts and required tools."""
        _require_agent_audit_actor(audit_principal)
        db = await get_database()
        async with write_scope(db, session) as scoped:
            await AgentConfigurationService._acquire_graph_lock(scoped)
            agent = await AgentDefinitionStore(db).get_agent(agent_id, session=scoped, for_update=True)
            if agent is None or (audit_principal is not None and not agent.is_active):
                return False
            if is_main_agent(agent) or agent.is_system_agent:
                raise PermissionError("Cannot delete code-defined agents")
            parent_result = await scoped.execute(
                select(AgentSubagents.parent_id)
                .where(AgentSubagents.child_id == agent_id, AgentSubagents.live())
                .order_by(AgentSubagents.parent_id)
            )
            parent_ids = [str(parent_id) for parent_id in parent_result.scalars().all()]
            delete_result = await scoped.execute(sa.delete(AgentModel).where(AgentModel.id == agent_id))
            success = bool(cast(sa.CursorResult[Any], delete_result).rowcount)
            if success:
                await delete_agent_bindings_in_session(scoped, agent_id)
                for active_parent_id in parent_ids:
                    await AgentConfigurationService._write_parent_sub_agent_count(scoped, active_parent_id)
                await sync_agent_tool_requirements(db, agent_ids=parent_ids, session=scoped)
                if audit_principal is not None:
                    await record_catalog_mutation(
                        scoped,
                        audit_principal,
                        action="agent.delete",
                        kind="agent",
                        resource_id=agent_id,
                        before=agent.model_dump(mode="json"),
                        after=None,
                    )
        if success:
            logger.info(f"Deleted agent '{agent.name}' (ID: {agent_id})")
        return success

    @staticmethod
    async def assign_sub_agent(
        parent_id: str,
        child_id: str,
        *,
        overrides: ToolAssignmentOverrides | None = None,
        principal: AuthenticatedPrincipal | None = None,
    ) -> None:
        """Assign ``child_id`` as a sub-agent of ``parent_id``. Idempotent.

        Raises ``ValueError`` when the link would create a cycle.
        """
        db = await get_database()
        async with write_scope(db, None) as session:
            await AgentConfigurationService._change_parent(child_id, parent_id, assigned=True, session=session)
            if overrides is not None:
                await AgentConfigurationService._save_child_policies(
                    session, parent_id, {child_id: overrides}, principal
                )

    @staticmethod
    async def _save_child_policies(
        session: AsyncSession,
        parent_id: str,
        overrides: dict[str, ToolAssignmentOverrides],
        principal: AuthenticatedPrincipal | None,
    ) -> None:
        if not overrides:
            return
        if principal is not None:
            await require_approval_overrides_within_policy(
                session, principal, {key: value.require_approval for key, value in overrides.items()}, sub_agents=True
            )
        await session.execute(
            text("""
            UPDATE agent_subagents r SET config=incoming.value, updated_at=CURRENT_TIMESTAMP
            FROM jsonb_each(CAST(:configs AS jsonb)) incoming
            WHERE r.parent_id=:parent AND r.child_id=incoming.key AND r.archived_at IS NULL
        """),
            {
                "parent": parent_id,
                "configs": json.dumps({key: value.model_dump(exclude_none=True) for key, value in overrides.items()}),
            },
        )

    @staticmethod
    async def unassign_sub_agent(parent_id: str, child_id: str) -> None:
        """Remove ``child_id`` from ``parent_id``'s sub-agents. Idempotent."""
        await AgentConfigurationService._change_parent(child_id, parent_id, assigned=False)

    @staticmethod
    async def _change_parent(
        child_id: str, parent_id: str, *, assigned: bool, session: AsyncSession | None = None
    ) -> None:
        db = await get_database()
        async with write_scope(db, session) as scoped:
            await AgentConfigurationService._acquire_graph_lock(scoped)
            if assigned:
                child = await AgentDefinitionStore(db).get_agent(child_id, session=scoped)
                if child is None or not child.is_active:
                    raise AgentConfigurationTargetMissing(f"Agent '{child_id}' not found")
                if is_main_agent(child) or (child.is_system_agent and not AgentFactory.is_sub_agent(child.name)):
                    raise AgentNotAssignableError(f"{child.name} cannot be assigned as a sub-agent.")
            current = (await AgentConfigurationService.list_active_parent_ids_by_child([child_id], session=scoped)).get(
                child_id, []
            )
            if (parent_id in current) == assigned:
                return
            desired = [*current, parent_id] if assigned else [pid for pid in current if pid != parent_id]
            await AgentConfigurationService._set_parent_agent_ids_in_session(scoped, child_id, desired)
            await sync_agent_tool_requirements(db, agent_ids=[child_id], session=scoped)

    @staticmethod
    async def list_active_parent_ids_by_child(
        child_ids: list[str] | None = None, *, session: AsyncSession | None = None
    ) -> dict[str, list[str]]:
        """Return the tenant's active parent assignments grouped by child."""
        db = await get_database()
        async with session_scope(db, session) as scoped_session:
            stmt = (
                select(AgentSubagents.child_id, AgentSubagents.parent_id)
                .where(AgentSubagents.live())
                .order_by(AgentSubagents.child_id, AgentSubagents.parent_id)
            )
            if child_ids is not None:
                stmt = stmt.where(AgentSubagents.child_id.in_(child_ids))
            result = await scoped_session.execute(stmt)
            parent_ids_by_child: dict[str, list[str]] = {}
            for child_id, parent_id in result.fetchall():
                parent_ids_by_child.setdefault(str(child_id), []).append(str(parent_id))
            return parent_ids_by_child

    @staticmethod
    def _cycle_lock_key() -> str:
        """Tenant-local lock key serializing mutations of the relationship graph."""
        return "subagent-relationship-graph"

    @staticmethod
    async def _acquire_graph_lock(session: AsyncSession) -> None:
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"),
            {"lock_key": AgentConfigurationService._cycle_lock_key()},
        )

    @staticmethod
    async def _add_children_in_session(session: AsyncSession, parent_id: str, child_ids: list[str]) -> None:
        """Add a new agent's explicitly bound children in the creation transaction."""
        if len(child_ids) != len(set(child_ids)):
            raise AgentConfigurationConflict("Sub-agent assignments cannot contain duplicate values")
        await AgentConfigurationService._acquire_graph_lock(session)
        await acquire_locks(
            session,
            [
                agent_lock_key(parent_id),
                *(agent_lock_key(key) for key in child_ids),
                *(relationship_lock_key(parent_id, key) for key in child_ids),
            ],
        )
        rows = (
            await session.execute(
                select(AgentModel.id, AgentModel.name, AgentModel.is_system_agent).where(
                    AgentModel.id.in_(child_ids), AgentModel.live(), AgentModel.available.is_(True)
                )
            )
        ).all()
        if set(child_ids) != {row.id for row in rows}:
            raise AgentConfigurationTargetMissing("A selected sub-agent is not active or does not exist")
        for row in rows:
            if (
                row.id == parent_id
                or is_main_agent(row)
                or (row.is_system_agent and not AgentFactory.is_sub_agent(row.name))
            ):
                raise AgentConfigurationConflict(f"Agent '{row.name}' cannot be assigned as a sub-agent")
        graph = await AgentConfigurationService._active_children_by_parent(session)
        if any(
            AgentConfigurationService._would_create_cycle_in_graph(parent_id, child_id, graph) for child_id in child_ids
        ):
            raise AgentConfigurationConflict("Sub-agent assignments would create a relationship cycle")
        await session.execute(
            text("""
            INSERT INTO agent_subagents (parent_id, child_id)
            SELECT :parent_id, child_id FROM unnest(CAST(:child_ids AS text[])) AS child_id
        """),
            {"parent_id": parent_id, "child_ids": child_ids},
        )
        await AgentConfigurationService._write_parent_sub_agent_counts(session, [parent_id])
        await sync_agent_tool_requirements(await get_database(), agent_ids=[parent_id, *child_ids], session=session)

    @staticmethod
    async def _active_children_by_parent(session: AsyncSession) -> dict[str, set[str]]:
        result = await session.execute(
            text("SELECT parent_id, child_id FROM agent_subagents WHERE archived_at IS NULL")
        )
        children_by_parent: dict[str, set[str]] = {}
        for row in result.fetchall():
            row_parent = str(row[0])
            row_child = str(row[1])
            children_by_parent.setdefault(row_parent, set()).add(row_child)
        return children_by_parent

    @staticmethod
    def _would_create_cycle_in_graph(
        parent_id: str,
        child_id: str,
        children_by_parent: dict[str, set[str]],
    ) -> bool:
        to_visit = list(children_by_parent.get(child_id, set()))
        visited: set[str] = set()
        while to_visit:
            current = to_visit.pop()
            if current == parent_id:
                return True
            if current in visited:
                continue
            visited.add(current)
            to_visit.extend(children_by_parent.get(current, set()) - visited)

        return False

    @staticmethod
    async def _set_parent_agent_ids_in_session(
        session: AsyncSession,
        child_id: str,
        parent_ids: list[str],
    ) -> list[str]:
        if len(parent_ids) != len(set(parent_ids)):
            raise AgentConfigurationConflict("Parent agent assignments cannot contain duplicate values")
        if child_id in parent_ids:
            raise AgentConfigurationConflict("A sub-agent cannot be its own parent")

        await AgentConfigurationService._acquire_graph_lock(session)

        children_by_parent = await AgentConfigurationService._active_children_by_parent(session)
        for parent_id in parent_ids:
            if AgentConfigurationService._would_create_cycle_in_graph(parent_id, child_id, children_by_parent):
                raise AgentConfigurationConflict(f"Parent agent '{parent_id}' would create a relationship cycle")

        current_result = await session.execute(
            text("SELECT parent_id FROM agent_subagents WHERE child_id = :child_id AND archived_at IS NULL"),
            {"child_id": child_id},
        )
        current_parent_ids = {str(row[0]) for row in current_result.fetchall()}
        desired_parent_ids = set(parent_ids)
        await acquire_locks(
            session,
            [
                agent_lock_key(child_id),
                *(agent_lock_key(parent_id) for parent_id in current_parent_ids | desired_parent_ids),
                *(relationship_lock_key(parent_id, child_id) for parent_id in current_parent_ids | desired_parent_ids),
            ],
        )
        result = await session.execute(
            select(AgentModel.id).where(
                AgentModel.id.in_(parent_ids),
                AgentModel.live(),
            )
        )
        existing_parent_ids = {str(parent_id) for parent_id in result.scalars().all()}
        missing_parent_ids = [parent_id for parent_id in parent_ids if parent_id not in existing_parent_ids]
        if missing_parent_ids:
            raise AgentConfigurationTargetMissing(f"Parent agents not found: {', '.join(missing_parent_ids)}")

        added = sorted(desired_parent_ids - current_parent_ids)
        if added:
            await session.execute(
                text(
                    "INSERT INTO agent_subagents (parent_id, child_id) "
                    "SELECT parent_id, :child_id FROM unnest(CAST(:parent_ids AS text[])) AS parent_id "
                    "ON CONFLICT (parent_id, child_id) DO UPDATE SET "
                    "archived_at = NULL, updated_at = CURRENT_TIMESTAMP"
                ),
                {"parent_ids": added, "child_id": child_id},
            )
        removed = sorted(current_parent_ids - desired_parent_ids)
        if removed:
            await session.execute(
                text(
                    "UPDATE agent_subagents SET archived_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP "
                    "WHERE parent_id = ANY(CAST(:parent_ids AS text[])) AND child_id = :child_id "
                    "AND archived_at IS NULL"
                ),
                {"parent_ids": removed, "child_id": child_id},
            )
        await AgentConfigurationService._write_parent_sub_agent_counts(
            session, sorted(current_parent_ids | desired_parent_ids)
        )

        # The caller reconciles the child's final resource set; doing that here
        # would validate its old skills during an atomic parent/resource update.
        db = await get_database()
        await sync_agent_tool_requirements(
            db, agent_ids=sorted(current_parent_ids | desired_parent_ids), session=session
        )
        return sorted(parent_ids)

    @staticmethod
    async def _write_parent_sub_agent_count(session, parent_id: str) -> None:
        await AgentConfigurationService._write_parent_sub_agent_counts(session, [parent_id])

    @staticmethod
    async def _write_parent_sub_agent_counts(session: AsyncSession, parent_ids: list[str]) -> None:
        if not parent_ids:
            return
        await session.execute(
            text(
                "UPDATE agents AS parent SET sub_agent_count = ("
                "SELECT COUNT(*) FROM agent_subagents "
                "WHERE parent_id = parent.id AND archived_at IS NULL"
                ") WHERE parent.id = ANY(CAST(:parent_ids AS text[]))"
            ),
            {"parent_ids": parent_ids},
        )


@dataclass(eq=False, repr=False)
class _AgentCreation:
    """Create one agent with its assignments, optional clone and audit in a single transaction."""

    user_id: str
    name: str
    description: str
    parent_ids: list[str]
    tool_ids: list[str]
    kb_ids: list[str]
    skill_ids: list[str]
    artifact_ids: list[str]
    guardrail_ids: list[str]
    mention_type_keys: list[str] | None
    label: str | None
    llm_config: dict[str, Any] | None
    memory_policy: MemoryPolicy | None
    icon: str | None
    icon_color: str | None
    animation_type: str | None
    kb_retrieval_options: KBRetrievalOptions | None
    sub_agent_assignment_overrides: dict[str, ToolAssignmentOverrides]
    available: bool
    voice: str | None
    style: str | None
    verbosity: str | None
    max_turns: int | None
    keep_messages: int
    additional_context: dict[str, Any] | None
    sub_agent_ids: list[str] | None
    tool_assignment_overrides: dict[str, ToolAssignmentOverrides] | None
    expected_tool_ids: list[str] | None
    prior_disabled_tool_ids: list[str] | None
    prompt_chips: list[PromptChip] | None
    tool_approval_overrides: dict[str, bool] | None
    block_ids: list[str] | None
    block_mutations: list[dict[str, Any]] | None
    authorize_kb_assignment: KnowledgeBaseAssignmentAuthorizer | None
    creation_metadata: dict[str, Any] | None
    clone_source_agent_id: str | None
    clone_source_config_fingerprint: str | None
    clone_source_definition: JsonObject | None
    clone_source_user_id: str | None
    clone_resource_changes: PreparedChanges | None
    record_initial_configuration: bool
    audit_principal: AuthenticatedPrincipal | None
    draft_creation: ResourceDraftCreation | None

    async def execute(self) -> AgentConfig:
        await self._validate_creation()

        self._build_config()
        self.prompt_snapshot = None
        if self.source_agent is not None and self.block_ids is None:
            raise InvalidPromptCompositionError("Cloning requires the tested prompt composition")
        if self.block_ids is None:
            prompt_catalog = await load_agent_prompt_block_catalog(
                self.name,
                owner_agent_id=self.agent_id,
                role=CREATED_AGENT_PROMPT_ROLE.value,
                rows=[*await PromptStore(self.db).list_prompt_blocks()],
            )
            self.block_ids = default_prompt_block_ids(prompt_catalog, agent_name=self.name)
            self.prompt_snapshot = prompt_block_snapshots(prompt_catalog, self.block_ids)
        # Boundary (QRY-1): caches are invalidated only after this transaction commits.
        async with session_scope(self.db, None) as session:
            await self._lock_and_validate_assignments(session)
            await self._insert_agent(session, self.block_ids)
            await self._copy_configuration(session)
            await self._check_and_apply_tool_overrides(session)
            if self.record_initial_configuration:
                await session.flush()
                initial = await capture_configuration(self.agent_id, self.user_id, session=session)
                self.agent_config.metadata = {
                    **self.metadata,
                    "initial_configuration": {
                        "fingerprint": initial.fingerprint,
                        "captured_at": initial.captured_at.isoformat(),
                        "user_id": self.user_id,
                    },
                }
                await session.execute(
                    sa.update(AgentModel)
                    .where(AgentModel.id == self.agent_id)
                    .values(extra_metadata=self.agent_config.metadata, updated_at=self.agent_config.updated_at)
                )
            if self.audit_principal is not None:
                stored = await AgentDefinitionStore(self.db).get_agent(self.agent_id, session=session)
                if stored is None:
                    raise RuntimeError("Created agent unavailable before catalog audit")
                await record_catalog_mutation(
                    session,
                    self.audit_principal,
                    action="agent.create",
                    kind="agent",
                    resource_id=self.agent_id,
                    before=None,
                    after=stored.model_dump(mode="json"),
                    origin_draft=self.origin_draft,
                )
            if self.draft_creation is not None:
                await self.draft_creation.finish(session, self.agent_id)
            await session.commit()
            created = self.agent_config

        await invalidate_prompt_block_caches(self.invalidated_block_ids, tenant_name=self.tenant_name)
        logger.info(f"Created agent '{self.name}' (ID: {self.agent_id})")
        return created

    async def _validate_creation(self) -> None:
        _require_agent_audit_actor(self.audit_principal, user_id=self.user_id)
        self.tenant_name = require_prompt_cache_tenant_name()
        self.db = await get_database()
        self.source_agent = (
            await AgentDefinitionStore(self.db).get_agent(self.clone_source_agent_id)
            if self.clone_source_agent_id is not None
            else None
        )
        if self.clone_source_agent_id is not None and (self.source_agent is None or not self.source_agent.is_active):
            raise AgentConfigurationTargetMissing(
                f"Clone source agent '{self.clone_source_agent_id}' not found or inactive"
            )
        if (self.clone_source_agent_id is None) != (self.clone_source_user_id is None):
            raise ValueError("A clone names both its source agent and the user whose view of it was tested")
        if self.clone_resource_changes is not None and self.clone_source_agent_id is None:
            raise ValueError("Resource changes are saved only on a clone")

        if not self.name:
            raise AgentConfigurationConflict("Sub-agent name is required")
        if self.name != self.name.strip():
            raise AgentConfigurationConflict("Sub-agent name cannot include leading or trailing whitespace")
        # Catalog targeting is name-based, so user agents cannot shadow code agents.
        AgentFactory.ensure_implementations_registered()
        if self.source_agent is not None:
            _require_supported_clone_implementation(self.source_agent)
        if AgentFactory.is_registered(self.name):
            raise AgentConfigurationConflict(
                f"Sub-agent name {self.name!r} collides with a built-in agent; choose a different name"
            )
        if self.block_mutations is not None and self.block_ids is None:
            raise InvalidPromptCompositionError("block_mutations require block_ids")
        if set(self.sub_agent_assignment_overrides) - set(self.sub_agent_ids or []):
            raise AgentConfigurationConflict("Overrides require an assigned sub-agent")

        self.agent_id = str(uuid.uuid4())
        self._created_at = utc_now_aware()
        self.agent_label = self.label if self.label else None
        self.selected_tool_ids = await validate_tool_ids(
            self.db, self.tool_ids, clone_source_agent_id=self.clone_source_agent_id
        )
        self.validated_kb_ids = await validate_knowledge_base_ids(
            self.db,
            self.kb_ids,
            authorize_assignment=self.authorize_kb_assignment,
        )
        self.validated_skill_ids = await validate_skill_ids(self.db, self.skill_ids)
        self.validated_artifact_ids = await validate_artifact_ids(
            self.db,
            self.artifact_ids,
            clone_source_agent_id=self.clone_source_agent_id,
        )
        self.validated_guardrail_ids = await validate_guardrail_ids(self.db, self.guardrail_ids)
        self.validated_tool_approval_overrides = validate_tool_approval_overrides(self.tool_approval_overrides)
        self.prior_disabled = (
            validate_tool_assignment_ids(self.prior_disabled_tool_ids)
            if self.prior_disabled_tool_ids is not None
            else []
        )
        if self.prior_disabled and (
            self.expected_tool_ids is None
            or set(self.prior_disabled) & set(self.selected_tool_ids)
            or not set(self.prior_disabled) <= set(self.expected_tool_ids)
        ):
            raise AgentConfigurationConflict("Prior tool choices require an exact required-tool binding")

    def _build_config(self) -> None:
        self.metadata = {
            **(
                {
                    key: value
                    for key, value in self.source_agent.metadata.items()
                    if key
                    not in {
                        "label",
                        "agent_lab_origin",
                        "evaluation_origin",
                        "initial_configuration",
                        "candidate_setup",
                        TENANT_CONFIGURABLE_LLM_METADATA_KEY,
                    }
                }
                if self.source_agent is not None and self.source_agent.metadata is not None
                else {}
            ),
            **(self.creation_metadata if self.creation_metadata is not None else {}),
            "ui_created": True,
            "created_via": "api",
        }
        if self.agent_label is not None:
            self.metadata["label"] = self.agent_label
        if self.icon_color is not None:
            self.metadata["icon_color"] = self.icon_color
        if self.animation_type is not None:
            self.metadata["animation_type"] = self.animation_type
        if self.mention_type_keys is not None:
            self.metadata[AGENT_MENTION_TYPE_KEYS_METADATA_KEY] = self.mention_type_keys
        try:
            model_config = build_llm_config(self.llm_config or {})
        except ValueError as exc:
            raise AgentConfigurationConflict(str(exc)) from exc
        self.agent_config = AgentConfig(
            id=self.agent_id,
            name=self.name,
            label=self.agent_label,
            description=self.description,
            icon=self.icon or "group",
            icon_color=self.icon_color,
            created_by_user_id=self.user_id,
            is_system_agent=False,
            available=self.available,
            sub_agent_count=0,
            llm_config=model_config,
            memory_policy=self.memory_policy if self.memory_policy is not None else MemoryPolicy(),
            additional_context=self.additional_context,
            max_turns=self.max_turns
            if self.max_turns is not None
            else self.source_agent.max_turns
            if self.source_agent is not None
            else DEFAULT_MAX_TURNS,
            voice=self.voice
            if self.voice is not None
            else self.source_agent.voice
            if self.source_agent is not None
            else "default",
            style=self.style
            if self.style is not None
            else self.source_agent.style
            if self.source_agent is not None
            else "default",
            verbosity=self.verbosity
            if self.verbosity is not None
            else self.source_agent.verbosity
            if self.source_agent is not None
            else DEFAULT_SUB_AGENT_VERBOSITY,
            prompt_chips=self.prompt_chips,
            kb_retrieval_options=self.kb_retrieval_options
            if self.kb_retrieval_options is not None
            else KBRetrievalOptions(),
            knowledge_bases=self.validated_kb_ids,
            keep_messages=self.keep_messages,
            metadata=self.metadata,
            created_at=self._created_at,
            updated_at=self._created_at,
            is_active=True,
        )
        if self.source_agent is not None:
            self.agent_config = self.agent_config.model_copy(
                update={
                    field: getattr(self.source_agent, field)
                    for field in (
                        "keep_messages",
                        "additional_context",
                        "prompt_chips",
                        "icon",
                        "icon_color",
                    )
                }
            )

    async def _lock_and_validate_assignments(self, session: AsyncSession) -> None:
        self.origin_draft = None
        if self.draft_creation is not None:
            self.origin_draft = await self.draft_creation.lock(session)
        await lock_catalog_resource_assignments(
            session,
            knowledge_base_ids=self.validated_kb_ids,
            skill_ids=self.validated_skill_ids,
            artifact_ids=self.validated_artifact_ids,
            tool_ids=[*self.selected_tool_ids, *self.prior_disabled],
        )
        await lock_agent_model_policy_in_session(session)
        if self.audit_principal is not None:
            await require_agent_catalog_read_access(
                session,
                self.audit_principal,
                skill_ids=self.validated_skill_ids,
                artifact_type_ids=self.validated_artifact_ids,
            )
            await require_agent_resource_visibility(
                session,
                self.audit_principal,
                tool_ids=[*self.selected_tool_ids, *self.prior_disabled],
                knowledge_base_ids=self.validated_kb_ids,
            )
            await require_configurable_agents(session, self.audit_principal, self.parent_ids)
            await require_approval_overrides_within_policy(
                session,
                self.audit_principal,
                {
                    **(self.validated_tool_approval_overrides or {}),
                    **{
                        tool_id: ToolAssignmentOverrides.model_validate(value).require_approval
                        for tool_id, value in (self.tool_assignment_overrides or {}).items()
                    },
                },
            )
        if self.source_agent is not None:
            await _require_unchanged_clone_source(
                session,
                self.source_agent,
                present(self.clone_source_user_id, "a clone names its tested user"),
                self.clone_source_config_fingerprint,
                self.clone_source_definition,
            )
        self.validated_kb_ids = await validate_knowledge_base_ids(
            self.db,
            self.validated_kb_ids,
            session=session,
            lock_for_assignment=True,
            authorize_assignment=self.authorize_kb_assignment,
        )

    async def _insert_agent(self, session: AsyncSession, block_ids: list[str]) -> None:
        await AgentCatalogStore(self.db).create_agent_in_session(session, self.agent_config)
        try:
            await session.flush()
        except IntegrityError as exc:
            if constraint_name(exc) != "uq_agents_name_ci":
                raise
            raise AgentConfigurationConflict(f"Agent name '{self.name}' is already in use") from exc
        if self.prior_disabled:
            seeded = (
                (
                    await session.execute(
                        text("""
                    INSERT INTO agent_tools (agent_id,tool_id,archived_at,assignment_source,config)
                    SELECT :agent_id,id,CURRENT_TIMESTAMP,'user','{}'::jsonb FROM tools
                    WHERE id=ANY(CAST(:ids AS uuid[])) AND available AND archived_at IS NULL
                    RETURNING tool_id::text
                """),
                        {"agent_id": self.agent_id, "ids": self.prior_disabled},
                    )
                )
                .scalars()
                .all()
            )
            if set(seeded) != set(self.prior_disabled):
                raise AgentConfigurationTargetMissing("A prior tool choice references an unavailable tool")
        await AgentConfigurationService._set_parent_agent_ids_in_session(session, self.agent_id, self.parent_ids)
        await AgentCatalogStore(self.db).replace_agent_assignments_in_session(
            session,
            self.agent_id,
            tool_ids=self.selected_tool_ids,
            kb_ids=self.validated_kb_ids,
            skill_ids=self.validated_skill_ids,
            artifact_ids=self.validated_artifact_ids,
            artifact_assignment_source=USER_ASSIGNMENT_SOURCE,
            tool_approval_overrides=self.validated_tool_approval_overrides,
        )
        if self.sub_agent_ids:
            await AgentConfigurationService._add_children_in_session(session, self.agent_id, self.sub_agent_ids)
            await AgentConfigurationService._save_child_policies(
                session, self.agent_id, self.sub_agent_assignment_overrides, self.audit_principal
            )
            self.agent_config.sub_agent_count = len(self.sub_agent_ids)
        # The selected guardrail instances commit with the agent row (the flush above satisfies the
        # agent_guardrails.agent_id FK), so a failure never leaves an agent without its selected guardrails.
        await GuardrailAssignmentStore(self.db).validate_guardrail_assignments_in_session(
            session, self.agent_id, self.validated_guardrail_ids
        )
        await GuardrailAssignmentStore(self.db).assign_guardrails_in_session(
            session, self.agent_id, self.validated_guardrail_ids, assigned_by=self.user_id
        )
        if self.prompt_snapshot is not None:
            await PromptStore(self.db).seed_agent_prompt_snapshot_in_session(
                session,
                agent_id=self.agent_id,
                block_ids=block_ids,
                snapshot_blocks=self.prompt_snapshot,
                actor_user_id=self.user_id,
            )
            self.invalidated_block_ids = {block["block_id"] for block in self.prompt_snapshot}
        else:
            self.invalidated_block_ids = await _apply_prompt_composition_in_session(
                session,
                agent_id=self.agent_id,
                agent_name=self.name,
                actor_user_id=self.user_id,
                block_ids=block_ids,
                block_mutations=self.block_mutations or [],
                source_agent=self.source_agent,
            )

    async def _copy_configuration(self, session: AsyncSession) -> None:
        if self.source_agent is not None:
            self.agent_config.sub_agent_count = await _copy_source_configuration_in_session(
                session,
                source_agent_id=present(self.source_agent.id, "a stored agent has an ID"),
                agent_id=self.agent_id,
            )
            await _require_unchanged_clone_source(
                session,
                self.source_agent,
                present(self.clone_source_user_id, "a clone names its tested user"),
                self.clone_source_config_fingerprint,
                self.clone_source_definition,
            )
            if self.clone_resource_changes is not None:
                try:
                    await save_promoted_changes(
                        self.db,
                        session,
                        self.agent_id,
                        self.clone_resource_changes,
                        present(self.audit_principal, "an audited creation names its principal"),
                    )
                except ValueError as exc:
                    raise AgentConfigurationConflict(str(exc)) from exc

    async def _check_and_apply_tool_overrides(self, session: AsyncSession) -> None:
        if self.expected_tool_ids is not None or self.tool_assignment_overrides:
            if self.expected_tool_ids is not None and self.prompt_chips is not None:
                target_names = {
                    chip.target_agent_name for chip in self.prompt_chips if chip.target_agent_name is not None
                }
                targets = (
                    (await session.execute(select(AgentModel.id).where(AgentModel.name.in_(target_names))))
                    .scalars()
                    .all()
                )
                await acquire_locks(session, [agent_lock_key(target) for target in targets])
                available_target_names = set(
                    (
                        await session.execute(
                            select(AgentModel.name).where(
                                AgentModel.name.in_(target_names),
                                AgentModel.live(),
                                AgentModel.available.is_(True),
                            )
                        )
                    ).scalars()
                )
                if target_names != available_target_names:
                    raise AgentConfigurationTargetMissing(
                        "A prompt chip's destination agent is not active or does not exist"
                    )
            assigned_tools = set(
                (
                    await session.execute(
                        text("SELECT tool_id::text FROM agent_tools WHERE agent_id=:id AND archived_at IS NULL"),
                        {"id": self.agent_id},
                    )
                ).scalars()
            )
            if self.expected_tool_ids is not None and set(self.expected_tool_ids) != assigned_tools:
                raise AgentConfigurationConflict("Destination resource requirements do not match the portable agent")
            if self.tool_assignment_overrides:
                if self.validated_tool_approval_overrides:
                    raise AgentConfigurationConflict("Use one tool assignment override field, not both")
                if set(self.tool_assignment_overrides) - assigned_tools:
                    raise AgentConfigurationConflict("Tool overrides must reference assigned tools")
                await session.execute(
                    text("""
                        UPDATE agent_tools AS target SET config=target.config || source.value
                        FROM jsonb_each(CAST(:overrides AS jsonb)) AS source
                        WHERE target.agent_id=:agent_id AND target.tool_id=CAST(source.key AS uuid)
                          AND target.archived_at IS NULL
                    """),
                    {
                        "agent_id": self.agent_id,
                        "overrides": json.dumps(
                            {
                                key: ToolAssignmentOverrides.model_validate(value).model_dump(exclude_none=True)
                                for key, value in self.tool_assignment_overrides.items()
                            }
                        ),
                    },
                )
