"""Sub-agent relationships, configuration, and resource assignments."""

from typing import Any
import uuid

import sqlalchemy as sa
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from config.settings import DEFAULT_AGENT_LLM_CONFIG, DEFAULT_MAX_REFLECTION_ATTEMPTS, DEFAULT_MAX_TURNS
from framework.agents.agent_factory import AgentFactory
from framework.agents.identity import is_main_agent
from framework.database.agent_mapping import agent_model_to_config
from framework.database.connection import get_database
from framework.database.migration_models import (
    Agent as AgentModel,
    AgentGuardrails,
    AgentSubagents,
    ArtifactModel,
    SkillModel,
    ToolModel,
)
from framework.extensions.catalog_exposure import is_artifact_exposed_in_catalog, is_tool_exposed_in_catalog
from framework.guardrails.seeding import seed_default_guardrails_for_agent
from framework.knowledge.retrieval_mode import RetrievalMode
from framework.llm.model_registry import (
    apply_llm_config_update,
    build_llm_config,
    normalize_supported_model_id,
    require_tenant_owned_system_agent_llm_config_update,
    validate_image_generation_model_id,
    validate_json_schema_model_id,
)
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import TENANT_CONFIGURABLE_LLM_METADATA_KEY, AgentConfig
from framework.models.enums import ExecutionType
from framework.models.kb_retrieval_options import KBRetrievalOptions
from framework.models.memory_policy import MemoryPolicy
from framework.models.prompt_chips import PromptChip
from framework.personalization import DEFAULT_SUB_AGENT_VERBOSITY
from framework.prompts.catalog import (
    default_prompt_block_ids,
    prompt_block_snapshots,
)
from framework.prompts.catalog_projection import build_agent_prompt_catalog
from framework.prompts.db_blocks import prompt_block_data_to_dict
from framework.prompts.errors import PromptBlockContractError
from framework.services.agent_resource_tool_requirements import (
    InvalidToolAssignmentsError,
    lock_catalog_resource_assignments,
    validate_tool_assignment_ids,
)
from framework.services.agent_tool_requirements import sync_agent_tool_requirements
from framework.services.execution_guard import (
    acquire_locks,
    agent_lock_key,
    relationship_lock_key,
    relationship_lock_keys,
)
from framework.services.knowledge_base_assignments import (
    KnowledgeBaseAssignmentAuthorizer,
    validate_knowledge_base_ids,
)
from framework.services.prompt_config_service import (
    get_prompt_config_service,
    invalidate_prompt_block_caches,
    require_prompt_cache_tenant_name,
)
from framework.tools.assignment import USER_ASSIGNMENT_SOURCE
from framework.utils.datetime_utils import utc_now_naive
from framework.utils.db_session import session_scope

logger = get_logger()


class InvalidPromptCompositionError(ValueError):
    """A create-time prompt-block composition is malformed or references unknown blocks."""


def _validate_reflection_model(model: object) -> str | None:
    """Validate an optional reflection model before any persistence work."""
    if model is None:
        return None
    normalized = normalize_supported_model_id(model, field_name="reflection model", allow_none=False)
    return validate_json_schema_model_id(normalized)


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
            agent_id=source_agent.id if source_agent is not None else agent_id,
            agent_name=source_agent.name if source_agent is not None else agent_name,
            role=ExecutionType.SUB_AGENT,
            block_ids=block_ids,
            custom_instructions=None,
            block_mutations=block_mutations,
        )
    except (ValueError, PromptBlockContractError) as exc:
        raise InvalidPromptCompositionError(str(exc)) from exc
    catalog = await build_agent_prompt_catalog(
        source_agent.name if source_agent is not None else agent_name,
        owner_agent_id=source_agent.id if source_agent is not None else agent_id,
        role=ExecutionType.SUB_AGENT.value,
        rows=projected_rows,
    )
    selected_block_ids = projected_config["block_ids"]
    try:
        snapshot_blocks = prompt_block_snapshots(catalog, selected_block_ids)
        db = await get_database()
        await db.seed_agent_prompt_snapshot_in_session(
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
        raise ValueError(f"{label.capitalize()} ids must be a list")
    if not raw_ids:
        return [], []

    validated_ids: list[str] = []
    seen: set[str] = set()
    uuid_ids: list[uuid.UUID] = []
    for raw_id in raw_ids:
        if not isinstance(raw_id, str):
            raise ValueError(f"{label.capitalize()} ids must be strings")
        try:
            parsed = uuid.UUID(raw_id)
        except ValueError as exc:
            raise ValueError(f"Invalid {label} id: {raw_id}") from exc

        resource_id = str(parsed)
        if raw_id != resource_id:
            raise ValueError(f"{label.capitalize()} id must use canonical UUID form: {raw_id}")
        if resource_id in seen:
            raise ValueError(f"Duplicate {label} id: {resource_id}")
        seen.add(resource_id)
        validated_ids.append(resource_id)
        uuid_ids.append(parsed)

    return validated_ids, uuid_ids


async def _validate_catalog_resource_ids(db: Any, raw_ids: list[str] | None, model: Any, label: str) -> list[str]:
    """Validate exact, unique, active catalog UUIDs before assignment."""
    validated_ids, uuid_ids = _parse_catalog_resource_ids(raw_ids, label)
    if not validated_ids:
        return []

    async with db.async_session_factory() as session:
        rows = await session.execute(
            sa.select(model.id).where(
                model.id.in_(uuid_ids),
                model.is_active.is_(True),
            )
        )
        existing = {str(resource_id) for resource_id in rows.scalars().all()}

    missing = [resource_id for resource_id in validated_ids if resource_id not in existing]
    if missing:
        raise ValueError(f"{label.capitalize()} ids not found or inactive: {', '.join(missing)}")

    return validated_ids


async def validate_skill_ids(db: Any, skill_ids: list[str] | None) -> list[str]:
    return await _validate_catalog_resource_ids(db, skill_ids, SkillModel, "skill")


async def validate_guardrail_ids(
    db: Any,
    guardrail_ids: list[str],
    *,
    agent_id: str | None = None,
) -> list[str]:
    """Resolve guardrail selections to catalog UUIDs.

    Hidden catalog rows may be retained only when the agent already has an
    instance, which preserves agent-owned assignments after a global admin
    disables a catalog guardrail. An empty list assigns none.
    """
    if len(guardrail_ids) != len(set(guardrail_ids)):
        raise ValueError("Guardrail ids cannot contain duplicate values")
    if not guardrail_ids:
        return []
    catalog = {row["slug"]: row for row in await db.list_active_db_guardrails()}
    assigned = set(await db.get_guardrails(agent_id)) if agent_id is not None else set()
    resolved: list[str] = []
    for slug in guardrail_ids:
        row = catalog.get(slug)
        if row is None:
            raise ValueError(f"Guardrail '{slug}' not found")
        if not (bool(row["enabled"]) and bool(row["available_in_catalog"])) and (
            agent_id is None or slug not in assigned
        ):
            raise ValueError(f"Guardrail '{slug}' is unavailable in the catalog and cannot be assigned to this agent")
        resolved.append(str(row["id"]))
    return resolved


async def validate_artifact_ids(
    db: Any,
    artifact_ids: list[str] | None,
    *,
    agent_id: str | None = None,
) -> list[str]:
    """Validate available artifacts, retaining assigned unavailable artifacts on edits."""
    validated_ids, uuid_ids = _parse_catalog_resource_ids(artifact_ids, "artifact")
    if not validated_ids and agent_id is None:
        return []

    async with db.async_session_factory() as session:
        if agent_id is None:
            rows = await session.execute(
                select(ArtifactModel.id, ArtifactModel.name, ArtifactModel.available).where(
                    ArtifactModel.id.in_(uuid_ids),
                    ArtifactModel.is_active.is_(True),
                    ArtifactModel.available.is_(True),
                )
            )
        else:
            rows = await session.execute(
                text("""
                    SELECT
                        a.id::text AS id,
                        a.name,
                        a.available,
                        EXISTS (
                            SELECT 1 FROM agent_artifacts existing
                            WHERE existing.agent_id = :agent_id
                              AND existing.artifact_id = a.id
                              AND existing.is_active = true
                        ) AS actively_assigned
                    FROM artifacts a
                    WHERE a.is_active = true
                      AND (
                          a.id = ANY(CAST(:artifact_ids AS uuid[]))
                          OR EXISTS (
                              SELECT 1 FROM agent_artifacts hidden_existing
                              WHERE hidden_existing.agent_id = :agent_id
                                AND hidden_existing.artifact_id = a.id
                                AND hidden_existing.is_active = true
                          )
                      )
                """),
                {"artifact_ids": validated_ids, "agent_id": agent_id},
            )
        artifact_rows = rows.fetchall()

    requested = set(validated_ids)
    existing: set[str] = set()
    preserved_hidden_ids: list[str] = []
    for row in artifact_rows:
        resource_id = str(row.id)
        exposed = is_artifact_exposed_in_catalog(str(row.name))
        actively_assigned = bool(getattr(row, "actively_assigned", False))
        if resource_id in requested and (bool(row.available) or actively_assigned) and (exposed or actively_assigned):
            existing.add(resource_id)
        if agent_id is not None and actively_assigned and not exposed:
            preserved_hidden_ids.append(resource_id)

    missing = [resource_id for resource_id in validated_ids if resource_id not in existing]
    if missing:
        raise ValueError(f"Artifact ids not found, inactive, or unavailable: {', '.join(missing)}")
    return [
        *validated_ids,
        *(resource_id for resource_id in sorted(preserved_hidden_ids) if resource_id not in requested),
    ]


async def validate_tool_ids(db: Any, tool_ids: list[str] | None, *, agent_id: str | None = None) -> list[str]:
    """Validate exact, unique tool catalog IDs.

    A tool id is accepted when it is an active catalog tool, or — when ``agent_id``
    is given — when that agent already carries an assignment row for it. The latter
    lets an assigned-but-catalog-disabled tool survive a hydrate -> save round-trip;
    genuinely unknown or never-assigned inactive ids still fail loudly.
    """
    if tool_ids is None:
        tool_ids = []
    if not tool_ids and agent_id is None:
        return []

    canonical_ids = validate_tool_assignment_ids(tool_ids)
    parsed_ids = [uuid.UUID(tool_id) for tool_id in canonical_ids]

    async with db.async_session_factory() as session:
        if agent_id is None:
            rows = await session.execute(
                select(ToolModel.id, ToolModel.name).where(ToolModel.id.in_(parsed_ids), ToolModel.is_active)
            )
        else:
            rows = await session.execute(
                text("""
                    SELECT
                        t.id::text AS id,
                        t.name,
                        t.is_active,
                        EXISTS (
                            SELECT 1 FROM agent_tools existing
                            WHERE existing.agent_id = :agent_id AND existing.tool_id = t.id
                        ) AS already_assigned,
                        EXISTS (
                            SELECT 1 FROM agent_tools active_existing
                            WHERE active_existing.agent_id = :agent_id
                              AND active_existing.tool_id = t.id
                              AND active_existing.is_active = true
                        ) AS actively_assigned
                    FROM tools t
                    WHERE t.id = ANY(CAST(:tool_ids AS uuid[]))
                       OR EXISTS (
                            SELECT 1 FROM agent_tools hidden_existing
                            WHERE hidden_existing.agent_id = :agent_id
                              AND hidden_existing.tool_id = t.id
                              AND hidden_existing.is_active = true
                      )
                """),
                {"tool_ids": canonical_ids, "agent_id": agent_id},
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
        active = bool(getattr(row, "is_active", True))
        if tool_id in requested and (active or already_assigned) and (exposed or actively_assigned):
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
    from agents.evaluation_judge_agent import EvaluationJudgeAgent
    from agents.main_agent import MainAgent
    from agents.model_council_agent import ModelCouncilAgent
    from agents.research_agent import ResearchAgent
    from agents.slack_agent import SlackAgent

    implementation = AgentFactory.list_implementations().get(source_agent.name)
    if implementation not in {MainAgent, ResearchAgent, SlackAgent, EvaluationJudgeAgent, ModelCouncilAgent}:
        raise ValueError(
            "This agent uses a custom code implementation that cannot be preserved in a new agent. "
            "Use a configuration-based agent for this improvement workflow."
        )


async def _copy_source_configuration_in_session(session: AsyncSession, *, source_agent_id: str, agent_id: str) -> int:
    """Copy assignment settings without adding resources excluded by the candidate."""
    await session.execute(
        text("""
        UPDATE agent_tools AS target SET config = source.config || target.config
        FROM agent_tools AS source
        WHERE target.agent_id = :agent_id AND source.agent_id = :source_agent_id
          AND target.tool_id = source.tool_id AND target.is_active = true AND source.is_active = true
    """),
        {"agent_id": agent_id, "source_agent_id": source_agent_id},
    )
    # Preserve new instance identity/audit fields while retaining the evaluated agent policy.
    fields = [
        column.name
        for column in AgentGuardrails.__table__.columns
        if column.name
        not in {
            "agent_id",
            "guardrail_id",
            "instance_id",
            "created_by_user_id",
            "updated_by_user_id",
            "created_at",
            "updated_at",
            "assignment_source",
            "is_active",
        }
    ]
    # Identifiers come exclusively from the schema, never user input.
    await session.execute(
        text(f"""
        UPDATE agent_guardrails AS target SET {", ".join(f"{field} = source.{field}" for field in fields)}
        FROM agent_guardrails AS source
        WHERE target.agent_id = :agent_id AND source.agent_id = :source_agent_id
          AND target.guardrail_id = source.guardrail_id
    """),
        {"agent_id": agent_id, "source_agent_id": source_agent_id},
    )
    result = await session.execute(
        text("""
        INSERT INTO agent_subagents (parent_id, child_id, config, is_active)
        SELECT CAST(:agent_id AS varchar(255)), child_id, config, true FROM agent_subagents
        WHERE parent_id = :source_agent_id AND is_active = true AND child_id <> :agent_id
        RETURNING child_id
    """),
        {"agent_id": agent_id, "source_agent_id": source_agent_id},
    )
    child_count = len(result.scalars().all())
    await session.execute(sa.update(AgentModel).where(AgentModel.id == agent_id).values(sub_agent_count=child_count))
    return child_count


class SubAgentService:
    """Service for managing sub-agents."""

    @staticmethod
    async def create_sub_agent(
        parent_agent_id: str,
        user_id: str,
        name: str,
        description: str,
        *,
        tool_ids: list[str],
        kb_ids: list[str],
        skill_ids: list[str],
        artifact_ids: list[str],
        guardrail_ids: list[str],
        label: str | None = None,
        llm_config: dict[str, Any] | None = None,
        memory_policy: MemoryPolicy | None = None,
        retrieval_mode: RetrievalMode = "both",
        icon: str | None = None,
        icon_type: str | None = None,
        icon_color: str | None = None,
        animation_type: str | None = None,
        kb_retrieval_options: KBRetrievalOptions | None = None,
        enable_reflection: bool = False,
        max_reflection_attempts: int = DEFAULT_MAX_REFLECTION_ATTEMPTS,
        reflection_model: str | None = None,
        image_generation_model: str | None = None,
        reflection_criteria: str | None = None,
        require_approval: bool = False,
        voice: str | None = None,
        style: str | None = None,
        verbosity: str | None = None,
        max_turns: int | None = None,
        prompt_chips: list[PromptChip] | None = None,
        parent_ids: list[str] | None = None,
        tool_approval_overrides: dict[str, bool] | None = None,
        block_ids: list[str] | None = None,
        block_mutations: list[dict[str, Any]] | None = None,
        authorize_kb_assignment: KnowledgeBaseAssignmentAuthorizer | None = None,
        enabled: bool = True,
        creation_metadata: dict[str, Any] | None = None,
        clone_source_agent_id: str | None = None,
        clone_source_config_fingerprint: str | None = None,
        clone_fingerprint_snapshot: bool = False,
    ) -> AgentConfig:
        """Create a new user sub-agent (dynamic, stored in tenant's database)."""
        reflection_model = _validate_reflection_model(reflection_model)
        if image_generation_model is not None:
            validate_image_generation_model_id(image_generation_model)
        if not isinstance(enabled, bool):
            raise ValueError("enabled must be a boolean")
        tenant_name = require_prompt_cache_tenant_name()
        db = await get_database()
        parent_agent = await db.get_agent(parent_agent_id)
        source_agent = await db.get_agent(clone_source_agent_id) if clone_source_agent_id is not None else None
        if clone_source_agent_id is not None and (source_agent is None or not source_agent.is_active):
            raise LookupError(f"Clone source agent '{clone_source_agent_id}' not found or inactive")
        if not parent_agent:
            raise LookupError(f"Parent agent '{parent_agent_id}' not found")

        if not name:
            raise ValueError("Sub-agent name is required")
        if name != name.strip():
            raise ValueError("Sub-agent name cannot include leading or trailing whitespace")
        # Catalog targeting is name-based, so user agents cannot shadow code agents.
        AgentFactory.ensure_implementations_registered()
        if source_agent is not None:
            _require_supported_clone_implementation(source_agent)
        if AgentFactory.is_registered(name):
            raise ValueError(f"Sub-agent name {name!r} collides with a built-in agent; choose a different name")
        if block_mutations is not None and block_ids is None:
            raise InvalidPromptCompositionError("block_mutations require block_ids")
        if not isinstance(require_approval, bool):
            raise ValueError("require_approval must be a boolean")

        agent_id = str(uuid.uuid4())
        _created_at = utc_now_naive()
        agent_label = label if label else None
        selected_tool_ids = await validate_tool_ids(db, tool_ids)
        validated_kb_ids = await validate_knowledge_base_ids(
            db,
            kb_ids,
            authorize_assignment=authorize_kb_assignment,
        )
        validated_skill_ids = await validate_skill_ids(db, skill_ids)
        validated_artifact_ids = await validate_artifact_ids(
            db,
            artifact_ids,
        )
        validated_guardrail_ids = await validate_guardrail_ids(db, guardrail_ids)
        validated_tool_approval_overrides = validate_tool_approval_overrides(tool_approval_overrides)
        desired_parent_ids = parent_ids if parent_ids is not None else [parent_agent_id]
        if desired_parent_ids and parent_agent_id not in desired_parent_ids:
            raise ValueError("parent_ids must include the parent agent from the request path")

        metadata = {
            **(
                {
                    key: value
                    for key, value in source_agent.metadata.items()
                    if key not in {"label", "agent_lab_origin", TENANT_CONFIGURABLE_LLM_METADATA_KEY}
                }
                if source_agent is not None and source_agent.metadata is not None
                else {}
            ),
            **(creation_metadata if creation_metadata is not None else {}),
            "require_approval": source_agent.metadata.get("require_approval", False)
            if source_agent is not None and source_agent.metadata is not None
            else require_approval,
            "ui_created": True,
            "created_via": "api",
        }
        if agent_label is not None:
            metadata["label"] = agent_label
        if icon_color is not None:
            metadata["icon_color"] = icon_color
        if animation_type is not None:
            metadata["animation_type"] = animation_type
        agent_config = AgentConfig(
            id=agent_id,
            name=name,
            label=agent_label,
            description=description,
            icon=icon or "group",
            icon_type=icon_type or "heroicon",
            icon_color=icon_color,
            created_by_user_id=user_id,
            is_system_agent=False,
            sub_agent_count=0,
            llm_config=build_llm_config(llm_config or {}, defaults=DEFAULT_AGENT_LLM_CONFIG),
            memory_policy=memory_policy if memory_policy is not None else MemoryPolicy(),
            retrieval_mode=retrieval_mode,
            additional_context=None,
            max_turns=max_turns
            if max_turns is not None
            else source_agent.max_turns
            if source_agent is not None
            else DEFAULT_MAX_TURNS,
            voice=voice if voice is not None else source_agent.voice if source_agent is not None else "default",
            style=style if style is not None else source_agent.style if source_agent is not None else "default",
            verbosity=verbosity
            if verbosity is not None
            else source_agent.verbosity
            if source_agent is not None
            else DEFAULT_SUB_AGENT_VERBOSITY,
            prompt_chips=prompt_chips,
            kb_retrieval_options=kb_retrieval_options if kb_retrieval_options is not None else KBRetrievalOptions(),
            enable_reflection=enable_reflection,
            reflection_model=reflection_model,
            image_generation_model=image_generation_model,
            reflection_criteria=reflection_criteria,
            max_reflection_attempts=max_reflection_attempts,
            knowledge_bases=validated_kb_ids,
            keep_messages=5,
            metadata=metadata,
            created_at=_created_at,
            updated_at=_created_at,
            is_active=True,
        )
        if source_agent is not None:
            agent_config = agent_config.model_copy(
                update={
                    field: getattr(source_agent, field)
                    for field in (
                        "keep_messages",
                        "additional_context",
                        "prompt_chips",
                        "icon",
                        "icon_type",
                        "icon_color",
                    )
                }
            )
        prompt_snapshot = None
        if source_agent is not None and block_ids is None:
            raise InvalidPromptCompositionError("Cloning requires the tested prompt composition")
        if block_ids is None:
            prompt_catalog = await build_agent_prompt_catalog(
                name,
                owner_agent_id=agent_id,
                role=ExecutionType.SUB_AGENT.value,
                rows=[prompt_block_data_to_dict(row) for row in await db.list_prompt_blocks()],
            )
            block_ids = default_prompt_block_ids(prompt_catalog, agent_name=name)
            prompt_snapshot = prompt_block_snapshots(prompt_catalog, block_ids)
        async with db.async_session_factory() as session:
            await lock_catalog_resource_assignments(
                session,
                knowledge_base_ids=validated_kb_ids,
                skill_ids=validated_skill_ids,
                artifact_ids=validated_artifact_ids,
                tool_ids=selected_tool_ids,
            )
            await db.lock_agent_model_policy_in_session(session)
            if source_agent is not None:
                from framework.services.evaluation_config_integrity import require_configuration_fingerprint

                await require_configuration_fingerprint(
                    source_agent.id,
                    user_id,
                    clone_source_config_fingerprint,
                    session=session,
                    snapshot=clone_fingerprint_snapshot,
                )
            validated_kb_ids = await validate_knowledge_base_ids(
                db,
                validated_kb_ids,
                session=session,
                lock_for_assignment=True,
                authorize_assignment=authorize_kb_assignment,
            )
            await db.create_agent_in_session(session, agent_config)
            await session.flush()
            await SubAgentService._set_parent_agent_ids_in_session(
                session, agent_id, desired_parent_ids, enabled=enabled
            )
            await db.replace_agent_assignments_in_session(
                session,
                agent_id,
                tool_ids=selected_tool_ids,
                kb_ids=validated_kb_ids,
                skill_ids=validated_skill_ids,
                artifact_ids=validated_artifact_ids,
                artifact_assignment_source=USER_ASSIGNMENT_SOURCE,
                tool_approval_overrides=validated_tool_approval_overrides,
            )
            # Seed the guardrail bindings on the SAME transaction (the flush above
            # satisfies the agent_guardrails.agent_id FK in-tx). Enforcement resolves
            # per-agent junction bindings at
            # runtime, so a seeding failure must roll the agent back rather than
            # persist an agent with the wrong guardrails — hence atomic with
            # creation, committed once here.
            await seed_default_guardrails_for_agent(
                db,
                agent_id,
                session=session,
                guardrail_ids=validated_guardrail_ids,
            )
            if prompt_snapshot is not None:
                await db.seed_agent_prompt_snapshot_in_session(
                    session,
                    agent_id=agent_id,
                    block_ids=block_ids,
                    snapshot_blocks=prompt_snapshot,
                    actor_user_id=user_id,
                )
                invalidated_block_ids = {block["block_id"] for block in prompt_snapshot}
            else:
                invalidated_block_ids = await _apply_prompt_composition_in_session(
                    session,
                    agent_id=agent_id,
                    agent_name=name,
                    actor_user_id=user_id,
                    block_ids=block_ids,
                    block_mutations=block_mutations or [],
                    source_agent=source_agent,
                )
            if source_agent is not None:
                agent_config.sub_agent_count = await _copy_source_configuration_in_session(
                    session, source_agent_id=source_agent.id, agent_id=agent_id
                )
                await require_configuration_fingerprint(
                    source_agent.id,
                    user_id,
                    clone_source_config_fingerprint,
                    session=session,
                    snapshot=clone_fingerprint_snapshot,
                )
            await session.commit()
            created = agent_config

        await invalidate_prompt_block_caches(invalidated_block_ids, tenant_name=tenant_name)
        logger.info(f"Created dynamic sub-agent '{name}' (ID: {agent_id})")
        return created

    @staticmethod
    async def update_sub_agent(
        agent_id: str,
        updates: dict[str, Any],
        parent_agent_id: str | None = None,
        authorize_kb_assignment: KnowledgeBaseAssignmentAuthorizer | None = None,
        allow_unassigned: bool = False,
    ) -> AgentConfig | None:
        """Update a sub-agent (database isolation ensures tenant ownership)."""
        db = await get_database()
        agent = await db.get_agent(agent_id)
        if not agent:
            return None

        updates = dict(updates)
        if updates.get("image_generation_model") is not None:
            validate_image_generation_model_id(updates["image_generation_model"])
        if "reflection_model" in updates:
            updates["reflection_model"] = _validate_reflection_model(updates["reflection_model"])
        if parent_agent_id is not None:
            parent_agent = await db.get_agent(parent_agent_id)
            if parent_agent is None:
                raise LookupError(f"Parent agent '{parent_agent_id}' not found")
            relationship_exists = await SubAgentService.relationship_exists(
                parent_agent_id,
                agent_id,
                include_disabled=True,
            )
            requested_parent_ids = updates.get("parent_ids")
            attaching_route_parent = isinstance(requested_parent_ids, list) and parent_agent_id in requested_parent_ids
            unassigned = (
                allow_unassigned
                and not is_main_agent(agent)
                and not await SubAgentService.list_parent_agent_ids(agent_id)
            )
            if not relationship_exists and not attaching_route_parent and not unassigned:
                raise LookupError(f"Sub-agent '{agent_id}' is not assigned to parent agent '{parent_agent_id}'")

        parent_update_requested = "parent_ids" in updates
        new_parent_ids: list[str] = []
        if parent_update_requested:
            new_parent_ids = updates.pop("parent_ids")
            if is_main_agent(agent):
                raise PermissionError("Cannot change MainAgent parent assignments")

        # ``require_approval`` is tenant-owned for every sub-agent, code-defined
        # ones included: the decorator only supplies the default. The rest of a
        # system agent's configuration stays code-managed.
        tenant_model_editable = agent.tenant_configurable_llm and not is_main_agent(agent)
        if agent.is_system_agent:
            allowed_system_fields = {
                "memory_policy",
                "kb_retrieval_options",
                "retrieval_mode",
                "enable_reflection",
                "max_reflection_attempts",
                "reflection_model",
                "image_generation_model",
                "reflection_criteria",
                "require_approval",
                "tool_ids",
                "kb_ids",
                "skill_ids",
                "artifact_ids",
                "guardrail_ids",
                "tool_approval_overrides",
                "llm_config",
            }
            if updates.keys() - allowed_system_fields:
                raise PermissionError("Cannot edit system agent configuration")
        if agent.is_system_agent and not tenant_model_editable and updates.get("llm_config") is not None:
            require_tenant_owned_system_agent_llm_config_update(agent.llm_config, updates["llm_config"])

        original_metadata = dict(agent.metadata or {})
        kb_update_requested = "kb_ids" in updates
        new_kb_ids: list[str] = []
        requested_kb_ids: list[str] = []
        if kb_update_requested:
            requested_kb_ids = updates.pop("kb_ids")
            new_kb_ids = await validate_knowledge_base_ids(
                db,
                requested_kb_ids,
                agent_id=agent_id,
                authorize_assignment=authorize_kb_assignment,
            )

        if "label" in updates:
            current_metadata = dict(updates.get("metadata") or original_metadata)
            label = updates.pop("label")
            if not isinstance(label, str):
                raise ValueError("label must be a string")
            if label:
                current_metadata["label"] = label
            else:
                current_metadata.pop("label", None)
            updates["metadata"] = current_metadata

        skill_update_requested = "skill_ids" in updates
        new_skill_ids: list[str] = []
        if skill_update_requested:
            new_skill_ids = await validate_skill_ids(db, updates.pop("skill_ids"))

        artifact_update_requested = "artifact_ids" in updates
        new_artifact_ids: list[str] = []
        if artifact_update_requested:
            new_artifact_ids = await validate_artifact_ids(
                db,
                updates.pop("artifact_ids"),
                agent_id=agent_id,
            )

        guardrail_update_requested = "guardrail_ids" in updates
        new_guardrail_ids: list[str] = []
        if guardrail_update_requested:
            new_guardrail_ids = await validate_guardrail_ids(
                db,
                updates.pop("guardrail_ids"),
                agent_id=agent_id,
            )

        tool_assignment_update_requested = "tool_ids" in updates
        new_tool_ids: list[str] = []
        if tool_assignment_update_requested:
            new_tool_ids = await validate_tool_ids(db, updates.pop("tool_ids"), agent_id=agent_id) or []
        raw_tool_approval_overrides = updates.pop("tool_approval_overrides", None)

        if "require_approval" in updates:
            current_metadata = dict(updates.get("metadata") or original_metadata)
            require_approval = updates.pop("require_approval")
            if not isinstance(require_approval, bool):
                raise ValueError("require_approval must be a boolean")
            current_metadata["require_approval"] = require_approval
            updates["metadata"] = current_metadata

        if "llm_config" in updates:
            llm_config = updates["llm_config"]
            if llm_config is None:
                updates.pop("llm_config")
            else:
                updates["llm_config"] = apply_llm_config_update(
                    agent.llm_config,
                    llm_config,
                    defaults=DEFAULT_AGENT_LLM_CONFIG,
                )

        if "icon_color" in updates or "animation_type" in updates:
            current_metadata = dict(updates.get("metadata") or agent.metadata or {})
            if "icon_color" in updates:
                current_metadata["icon_color"] = updates.pop("icon_color")
            if "animation_type" in updates:
                current_metadata["animation_type"] = updates.pop("animation_type")
            updates["metadata"] = current_metadata

        async with db.async_session_factory() as session:
            await lock_catalog_resource_assignments(
                session,
                knowledge_base_ids=requested_kb_ids if kb_update_requested else None,
                skill_ids=new_skill_ids if skill_update_requested else None,
                artifact_ids=new_artifact_ids if artifact_update_requested else None,
                tool_ids=new_tool_ids if tool_assignment_update_requested else None,
            )
            if "llm_config" in updates or updates.get("is_active") is True:
                await db.lock_agent_model_policy_in_session(session)
            if kb_update_requested:
                new_kb_ids = await validate_knowledge_base_ids(
                    db,
                    requested_kb_ids,
                    agent_id=agent_id,
                    session=session,
                    lock_for_assignment=True,
                    authorize_assignment=authorize_kb_assignment,
                )
            if parent_update_requested:
                await SubAgentService._set_parent_agent_ids_in_session(session, agent_id, new_parent_ids)
            tool_approval_overrides = validate_tool_approval_overrides(raw_tool_approval_overrides)
            updated = await db.update_agent_configuration_in_session(
                session,
                agent_id,
                updates,
                tool_ids=new_tool_ids if tool_assignment_update_requested else None,
                kb_ids=new_kb_ids if kb_update_requested else None,
                skill_ids=new_skill_ids if skill_update_requested else None,
                artifact_ids=new_artifact_ids if artifact_update_requested else None,
                guardrail_ids=new_guardrail_ids if guardrail_update_requested else None,
                tool_approval_overrides=tool_approval_overrides,
            )
            if updated is None:
                raise LookupError(f"Sub-agent '{agent_id}' no longer exists")
            await session.commit()

        logger.info(f"Updated sub-agent '{agent.name}' (ID: {agent_id})")
        return updated

    @staticmethod
    async def delete_sub_agent(
        agent_id: str, parent_agent_id: str | None = None, *, allow_unassigned: bool = False
    ) -> bool:
        """Delete a sub-agent (database isolation ensures tenant ownership)."""
        db = await get_database()
        if parent_agent_id is not None:
            await SubAgentService.require_sub_agent(
                parent_agent_id, agent_id, include_disabled=True, allow_unassigned=allow_unassigned
            )

        agent = await db.get_agent(agent_id)
        if not agent:
            return False
        if is_main_agent(agent) or agent.is_system_agent:
            raise PermissionError("Cannot delete system agents")

        async with db.async_session_factory() as session:
            await SubAgentService._acquire_graph_lock(session)
            parent_result = await session.execute(
                select(AgentSubagents.parent_id)
                .where(
                    AgentSubagents.child_id == agent_id,
                    AgentSubagents.is_active.is_(True),
                )
                .order_by(AgentSubagents.parent_id)
            )
            parent_ids = [str(parent_id) for parent_id in parent_result.scalars().all()]
            delete_result = await session.execute(sa.delete(AgentModel).where(AgentModel.id == agent_id))
            success = bool(delete_result.rowcount)
            if success:
                for active_parent_id in parent_ids:
                    await SubAgentService._write_parent_sub_agent_count(session, active_parent_id)
                await sync_agent_tool_requirements(db, agent_ids=parent_ids, session=session)
            await session.commit()
        if success:
            logger.info(f"Deleted sub-agent '{agent.name}' (ID: {agent_id})")
        return success

    @staticmethod
    async def list_sub_agent_relationships(
        parent_agent_id: str,
        include_system_agents: bool = True,
        include_disabled: bool = False,
        *,
        session: AsyncSession | None = None,
    ) -> list[tuple[AgentConfig, bool]]:
        """List sub-agent relationships assigned to a parent agent."""
        db = await get_database()
        async with session_scope(db, session) as scoped_session:
            stmt = (
                select(AgentModel, AgentSubagents.is_active)
                .join(AgentModel, AgentModel.id == AgentSubagents.child_id)
                .where(
                    AgentSubagents.parent_id == parent_agent_id,
                    AgentModel.is_active.is_(True),
                )
                .order_by(AgentSubagents.created_at, AgentSubagents.child_id)
            )
            if not include_disabled:
                stmt = stmt.where(AgentSubagents.is_active.is_(True))
            if not include_system_agents:
                stmt = stmt.where(AgentModel.is_system_agent.is_(False))
            result = await scoped_session.execute(stmt)
            return [(agent_model_to_config(agent), bool(enabled)) for agent, enabled in result.fetchall()]

    @staticmethod
    async def list_unassigned_agents(*, session: AsyncSession | None = None) -> list[AgentConfig]:
        """Tenant-local parentless agents for the authorized admin settings catalog."""
        db = await get_database()
        async with session_scope(db, session) as scoped_session:
            active_parent = (
                select(AgentSubagents.child_id)
                .where(
                    AgentSubagents.child_id == AgentModel.id,
                    AgentSubagents.is_active.is_(True),
                )
                .exists()
            )
            result = await scoped_session.execute(
                select(AgentModel).where(AgentModel.is_active.is_(True), ~active_parent).order_by(AgentModel.id)
            )
            agents = [agent_model_to_config(row) for row in result.scalars().all()]
            return [agent for agent in agents if not is_main_agent(agent)]

    @staticmethod
    async def list_sub_agents(
        parent_agent_id: str,
        include_system_agents: bool = True,
        include_disabled: bool = False,
    ) -> list[AgentConfig]:
        """List sub-agents assigned to a parent agent in the current tenant."""
        relationships = await SubAgentService.list_sub_agent_relationships(
            parent_agent_id,
            include_system_agents=include_system_agents,
            include_disabled=include_disabled,
        )
        sub_agents = [agent for agent, _enabled in relationships]
        return sub_agents

    @staticmethod
    async def require_sub_agent(
        parent_agent_id: str,
        child_agent_id: str,
        *,
        include_disabled: bool = False,
        allow_unassigned: bool = False,
    ) -> AgentConfig:
        """Return a child sub-agent only when it belongs to the given parent."""
        db = await get_database()
        parent_agent = await db.get_agent(parent_agent_id)
        if not parent_agent:
            raise LookupError(f"Parent agent '{parent_agent_id}' not found")

        child_agent = await db.get_agent(child_agent_id)
        if not child_agent:
            raise LookupError(f"Sub-agent '{child_agent_id}' not found")

        if not await SubAgentService.relationship_exists(
            parent_agent_id, child_agent_id, include_disabled=include_disabled
        ) and not (
            allow_unassigned
            and not is_main_agent(child_agent)
            and not await SubAgentService.list_parent_agent_ids(child_agent_id)
        ):
            raise LookupError(f"Sub-agent '{child_agent_id}' is not assigned to parent agent '{parent_agent_id}'")

        return child_agent

    @staticmethod
    async def relationship_exists(
        parent_id: str, child_id: str, *, include_disabled: bool = False, session: AsyncSession | None = None
    ) -> bool:
        """Return whether a parent-child relationship exists."""
        db = await get_database()
        async with session_scope(db, session) as scoped_session:
            active_clause = "" if include_disabled else " AND is_active = true"
            result = await scoped_session.execute(
                text(
                    "SELECT 1 FROM agent_subagents "
                    f"WHERE parent_id = :parent_id AND child_id = :child_id{active_clause} LIMIT 1"
                ),
                {"parent_id": parent_id, "child_id": child_id},
            )
            return result.first() is not None

    @staticmethod
    async def get_relationship_enabled(parent_id: str, child_id: str) -> bool | None:
        """Return the persisted enabled state for a parent-child relationship."""
        db = await get_database()
        async with db.async_session_factory() as session:
            result = await session.execute(
                text(
                    "SELECT is_active FROM agent_subagents "
                    "WHERE parent_id = :parent_id AND child_id = :child_id LIMIT 1"
                ),
                {"parent_id": parent_id, "child_id": child_id},
            )
            row = result.first()
            if row is None:
                return None
            return bool(row[0])

    @staticmethod
    async def list_parent_agent_ids(child_id: str) -> list[str]:
        """Return every active parent assigned to a child agent."""
        parent_ids_by_child = await SubAgentService.list_active_parent_ids_by_child([child_id])
        return parent_ids_by_child.get(child_id, [])

    @staticmethod
    async def list_active_parent_ids_by_child(
        child_ids: list[str] | None = None, *, session: AsyncSession | None = None
    ) -> dict[str, list[str]]:
        """Return the tenant's active parent assignments grouped by child."""
        db = await get_database()
        async with session_scope(db, session) as scoped_session:
            stmt = (
                select(AgentSubagents.child_id, AgentSubagents.parent_id)
                .where(AgentSubagents.is_active.is_(True))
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
            {"lock_key": SubAgentService._cycle_lock_key()},
        )

    @staticmethod
    async def would_create_cycle(parent_id: str, child_id: str, session: AsyncSession | None = None) -> bool:
        """Return whether adding parent -> child would create a relationship cycle.

        When ``session`` is provided the graph is read inside the caller's
        transaction so pending (uncommitted-but-locked) edges are observed.
        """
        if parent_id == child_id:
            return True

        if session is not None:
            return await SubAgentService._cycle_via_session(session, parent_id, child_id)

        db = await get_database()
        async with db.async_session_factory() as owned_session:
            return await SubAgentService._cycle_via_session(owned_session, parent_id, child_id)

    @staticmethod
    async def _cycle_via_session(session: AsyncSession, parent_id: str, child_id: str) -> bool:
        children_by_parent = await SubAgentService._active_children_by_parent(session)
        return SubAgentService._would_create_cycle_in_graph(parent_id, child_id, children_by_parent)

    @staticmethod
    async def _active_children_by_parent(session: AsyncSession) -> dict[str, set[str]]:
        result = await session.execute(text("SELECT parent_id, child_id FROM agent_subagents WHERE is_active = true"))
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
    async def set_relationship_enabled(parent_id: str, child_id: str, enabled: bool) -> bool:
        """Enable or disable an existing parent-child relationship.

        Every relationship mutation shares the graph lock so exact parent-set
        updates cannot race individual toggles. New relationships must be created
        through the parent-set assignment path.
        """
        db = await get_database()
        async with db.async_session_factory() as session:
            await SubAgentService._acquire_graph_lock(session)
            await acquire_locks(session, relationship_lock_keys(parent_id, {child_id}))
            params = {"parent_id": parent_id, "child_id": child_id}
            relationship_result = await session.execute(
                text("SELECT 1 FROM agent_subagents WHERE parent_id = :parent_id AND child_id = :child_id"),
                params,
            )
            if relationship_result.first() is None:
                await session.commit()
                return False
            if enabled:
                lock_key = SubAgentService._cycle_lock_key()
                logger.debug(
                    f"Acquired sub-agent cycle lock {lock_key}",
                    event="subagent.cycle_lock_acquired",
                    data={"lock_key": lock_key, "parent_id": parent_id, "child_id": child_id, "operation": "enable"},
                )
                if await SubAgentService.would_create_cycle(parent_id, child_id, session=session):
                    raise ValueError("Sub-agent relationship would create a cycle")
            result = await session.execute(
                text(
                    "UPDATE agent_subagents "
                    "SET is_active = :is_active, updated_at = CURRENT_TIMESTAMP "
                    "WHERE parent_id = :parent_id AND child_id = :child_id"
                ),
                {**params, "is_active": enabled},
            )
            if result.rowcount:
                await SubAgentService._write_parent_sub_agent_count(session, parent_id)
                await sync_agent_tool_requirements(db, agent_ids=[parent_id, child_id], session=session)
            await session.commit()
            return bool(result.rowcount)

    @staticmethod
    async def set_parent_agent_ids(child_id: str, parent_ids: list[str]) -> list[str]:
        """Replace a child's active parent set in one graph transaction."""
        db = await get_database()
        async with db.async_session_factory() as session:
            result = await SubAgentService._set_parent_agent_ids_in_session(session, child_id, parent_ids)
            await sync_agent_tool_requirements(db, agent_ids=[child_id], session=session)
            await session.commit()
            return result

    @staticmethod
    async def _set_parent_agent_ids_in_session(
        session: AsyncSession,
        child_id: str,
        parent_ids: list[str],
        *,
        enabled: bool = True,
    ) -> list[str]:
        if len(parent_ids) != len(set(parent_ids)):
            raise ValueError("Parent agent assignments cannot contain duplicate values")
        if child_id in parent_ids:
            raise ValueError("A sub-agent cannot be its own parent")

        await SubAgentService._acquire_graph_lock(session)

        result = await session.execute(
            select(AgentModel.id).where(
                AgentModel.id.in_(parent_ids),
                AgentModel.is_active.is_(True),
            )
        )
        existing_parent_ids = {str(parent_id) for parent_id in result.scalars().all()}
        missing_parent_ids = [parent_id for parent_id in parent_ids if parent_id not in existing_parent_ids]
        if missing_parent_ids:
            raise LookupError(f"Parent agents not found: {', '.join(missing_parent_ids)}")

        children_by_parent = await SubAgentService._active_children_by_parent(session)
        for parent_id in parent_ids:
            if SubAgentService._would_create_cycle_in_graph(parent_id, child_id, children_by_parent):
                raise ValueError(f"Parent agent '{parent_id}' would create a relationship cycle")

        current_result = await session.execute(
            text("SELECT parent_id FROM agent_subagents WHERE child_id = :child_id AND is_active = true"),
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

        for parent_id in parent_ids:
            if parent_id in current_parent_ids:
                continue
            await session.execute(
                text(
                    "INSERT INTO agent_subagents (parent_id, child_id, is_active) "
                    "VALUES (:parent_id, :child_id, :enabled) "
                    "ON CONFLICT (parent_id, child_id) DO UPDATE SET "
                    "is_active = :enabled, updated_at = CURRENT_TIMESTAMP"
                ),
                {"parent_id": parent_id, "child_id": child_id, "enabled": enabled},
            )
        for parent_id in current_parent_ids - desired_parent_ids:
            await session.execute(
                text(
                    "UPDATE agent_subagents SET is_active = false, updated_at = CURRENT_TIMESTAMP "
                    "WHERE parent_id = :parent_id AND child_id = :child_id"
                ),
                {"parent_id": parent_id, "child_id": child_id},
            )
        for parent_id in current_parent_ids | desired_parent_ids:
            await SubAgentService._write_parent_sub_agent_count(session, parent_id)

        # The caller reconciles the child's final resource set; doing that here
        # would validate its old skills during an atomic parent/resource update.
        db = await get_database()
        await sync_agent_tool_requirements(
            db, agent_ids=sorted(current_parent_ids | desired_parent_ids), session=session
        )
        return sorted(parent_ids)

    @staticmethod
    async def _write_parent_sub_agent_count(session, parent_id: str) -> None:
        await session.execute(
            text(
                "UPDATE agents SET sub_agent_count = ("
                "SELECT COUNT(*) FROM agent_subagents "
                "WHERE parent_id = :parent_id AND is_active = true"
                ") WHERE id = :parent_id"
            ),
            {"parent_id": parent_id},
        )
