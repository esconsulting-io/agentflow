"""
Tenant bootstrap — idempotent convergence of code-defined system data into a tenant DB.

Follows the Kubernetes reconciliation loop pattern (level-triggered, idempotent):
- Read desired state from code (decorators, registries, specs)
- Read actual state from DB
- Converge actual → desired via idempotent upserts

Called on every startup for the pre-warmed tenant and lazily on first request
for all other tenants. Safe to call repeatedly.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
import json
from typing import TYPE_CHECKING, Any
import uuid

from sqlalchemy import Row, text

from config.settings import MAIN_AGENT_NAME
from framework.agents.agent_factory import AgentFactory
from framework.agents.sub_agent import SubAgent as SubAgentBase
from framework.artifacts.defaults import ArtifactDefault, artifact_id_for, load_artifact_defaults
from framework.bootstrap.composition import validate_composition
from framework.bootstrap.resource_catalog import RenderedSkill, sync_resource_defaults
from framework.budget.contributed_context import snapshot_budget_policy_defaults
from framework.budget.policy_initialization import initialize_budget_policies_in_session
from framework.database.agent_mapping import tenant_configurable_llm_from_metadata
from framework.database.connection import get_current_tenant
from framework.extensions.contributions import extension_contribution_registry
from framework.extensions.loader import load_configured_extensions
from framework.guardrails.constants import GUARDRAIL_POLICY_NATIVE_MODELS
from framework.guardrails.definitions import GuardrailDefinition, load_guardrail_definitions
from framework.knowledge.system_kbs import load_tenant_system_kb_specs, sync_system_kb_catalog
from framework.llm.model_registry import (
    TENANT_OWNED_SYSTEM_AGENT_LLM_CONFIG_KEYS,
    ReasoningNotSupportedError,
    build_llm_config,
    configured_llm_reasoning,
    get_model_spec,
    reasoning_effort_as_reasoning,
    resolve_reasoning,
)
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import TENANT_CONFIGURABLE_LLM_METADATA_KEY, AgentConfig
from framework.models.enums import ExecutionType
from framework.observability.metrics import safe_increment
from framework.observability.usage_context import RESERVED_USAGE_AGENT_NAMES
from framework.prompts.block_registry import invalidate_tenant_prompt_block_cache
from framework.prompts.catalog import build_agent_prompt_block_catalog, default_prompt_block_ids, prompt_block_snapshots
from framework.prompts.configuration import validate_prompt_block_ids
from framework.registry import tool_registry
from framework.services.agent_tool_requirements import sync_agent_tool_requirements
from framework.services.brand_profile_service import get_brand_profile
from framework.services.brand_template_renderer import render_brand_skill
from framework.services.execution_guard import acquire_locks, agent_lock_key
from framework.services.prompt_config_service import invalidate_prompt_block_caches
from framework.services.tenant_config_service import get_brand_assets
from framework.services.tenant_llm_service import (
    chat_model_waterfall,
    get_available_guardrail_model_ids,
    get_tenant_llm_service,
)
from framework.skills.defaults import SkillDefault, load_skill_defaults, skill_id_for
from framework.toolkits.discovery import import_toolkit_modules
from framework.tools.discovery import import_tool_modules
from framework.utils.scheduled_job_time import calculate_next_run
from framework.workers.scheduled_job_handlers import get_scheduled_job_specs

logger = get_logger()

if TYPE_CHECKING:
    from framework.database.postgresql import PostgreSQLDatabase


@dataclass
class BootstrapResult:
    agents_upserted: int = 0
    orphans_deleted: int = 0
    relationships_synced: int = 0
    tools_synced: int = 0
    kbs_synced: int = 0
    skills_synced: int = 0
    artifacts_synced: int = 0
    guardrails_synced: int = 0
    counts_updated: int = 0
    prompt_defaults_seeded: int = 0
    scheduled_jobs_seeded: int = 0
    reserved_name_collisions: int = 0


class TenantBootstrapError(RuntimeError):
    """Raised when a bootstrap step fails; the steps after it do not run."""

    def __init__(self, tenant: str, step: str, cause: Exception):
        self.tenant = tenant
        self.step = step
        super().__init__(f"Tenant bootstrap for '{tenant}' failed at step '{step}': {cause}")


class TenantBootstrapDeferred(RuntimeError):
    """Raised when another catalog converger held the tenant lock, so the tenant must be bootstrapped again."""

    retry_after_seconds = 5

    def __init__(self, tenant: str):
        self.tenant = tenant
        super().__init__(f"Tenant bootstrap for '{tenant}' is waiting for catalog convergence")


def _build_agent_data(name: str, config: AgentConfig) -> dict[str, Any]:
    """Build an ``agents`` row dict from a registered name and its decorator ``AgentConfig``."""
    metadata: dict[str, Any] = {TENANT_CONFIGURABLE_LLM_METADATA_KEY: config.tenant_configurable_llm}
    if config.label is not None:
        metadata["label"] = config.label
    if config.icon_color is not None:
        metadata["icon_color"] = config.icon_color

    agent_data: dict[str, Any] = {
        "name": name,
        "description": config.description,
        "icon": config.icon,
        "icon_type": config.icon_type,
        "is_system_agent": True,
        "is_active": True,
        "voice": config.voice,
        "style": config.style,
        "verbosity": config.verbosity,
        "retrieval_mode": config.retrieval_mode,
        "enable_reflection": config.enable_reflection,
        "llm_config": build_llm_config(config.llm_config),
        "max_turns": config.max_turns,
        "max_reflection_attempts": config.max_reflection_attempts,
        "reflection_model": config.reflection_model,
        "reflection_criteria": config.reflection_criteria,
        "metadata": metadata,
    }
    if config.id is not None:
        agent_data["agent_id"] = config.id
    return agent_data


def _merge_tenant_owned_llm_config(name: str, agent_data: dict[str, Any], existing_llm_config: Any) -> None:
    """Carry the tenant's reasoning choice onto the code-owned ``llm_config``.

    Reasoning is tenant-owned on system agents; every other key converges from
    code. A saved choice the code-owned model can no longer honour is dropped
    with a warning so the agent falls back to that model's default rather than
    failing every turn.
    """
    if not isinstance(existing_llm_config, dict):
        return
    tenant_owned = {
        key: value
        for key, value in existing_llm_config.items()
        if key in TENANT_OWNED_SYSTEM_AGENT_LLM_CONFIG_KEYS and value is not None
    }
    if not tenant_owned:
        return
    merged = {
        **{
            key: value
            for key, value in agent_data["llm_config"].items()
            if key not in TENANT_OWNED_SYSTEM_AGENT_LLM_CONFIG_KEYS
        },
        **tenant_owned,
    }
    model = merged.get("model")
    try:
        merged = reasoning_effort_as_reasoning(merged)
        reasoning = configured_llm_reasoning(merged)
        # A code-owned config without a model resolves its model per run; the
        # saved reasoning is then checked against that model at dispatch.
        if reasoning is not None and model is not None:
            resolve_reasoning(reasoning, get_model_spec(model))
        agent_data["llm_config"] = build_llm_config(merged)
    except (ReasoningNotSupportedError, ValueError) as exc:
        logger.warning(
            f"Dropped saved reasoning for system agent '{name}': not valid for code-owned model '{model}'",
            event="tenant_bootstrap.system_agent_reasoning_dropped",
            data={"agent_name": name, "model": model, "saved": tenant_owned, "error": str(exc)},
        )


def _system_agent_ids_by_name(rows: Iterable[Row]) -> dict[str, str]:
    """Map system agent names to ids, refusing rows whose id is not a UUID.

    Default grants write these ids into uuid-typed resource bindings; a
    slug-id row that claims a system agent's name is named here instead of
    failing as an asyncpg cast error inside the grant INSERT.
    """
    ids_by_name = {row.name: row.id for row in rows}
    malformed = {name: agent_id for name, agent_id in ids_by_name.items() if not _is_uuid(agent_id)}
    if malformed:
        detail = "; ".join(f"{name!r}: {agent_id!r}" for name, agent_id in sorted(malformed.items()))
        raise RuntimeError(f"System agent rows carry non-UUID ids — refusing default resource grants: {detail}")
    return ids_by_name


def _is_uuid(value: str) -> bool:
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


async def _assert_tenant_database(db: PostgreSQLDatabase, tenant: str) -> None:
    """Fail unless ``db`` is connected to the current tenant's database.

    AgentFlow's isolation boundary is database-per-tenant (the database name is
    the tenant name), so tenant tables carry no tenant_id column and every
    bootstrap query relies on this connection being the tenant's own.
    """
    async with db.async_session_factory() as session:
        database_name = await session.scalar(text("SELECT current_database()"))
    if database_name != tenant:
        raise RuntimeError(f"Tenant bootstrap received database {database_name!r} while current tenant is {tenant!r}")


async def _upsert_system_agents(db: PostgreSQLDatabase) -> int:
    """Upsert all registered system agent implementations into the DB.

    A tenant-created agent that already holds a system agent's name keeps it;
    that system agent is skipped with a warning.
    """
    configs: dict[str, AgentConfig] = {}
    for name, cls in AgentFactory.list_implementations().items():
        agent_config = cls._agent_config
        if agent_config is None:
            raise ValueError(f"System agent {name!r} has no @agent or @sub_agent configuration")
        if name == MAIN_AGENT_NAME and agent_config.tenant_configurable_llm:
            raise ValueError(f"System agent {name!r} cannot opt into tenant-configurable llm_config")
        configs[name] = agent_config

    async with db.async_session_factory() as session:
        rows = await session.execute(
            text(
                "SELECT name, is_system_agent, extra_metadata AS metadata, llm_config, enable_reflection, "
                "retrieval_mode, max_reflection_attempts, reflection_model, reflection_criteria "
                "FROM agents WHERE lower(name) = ANY(:names)"
            ),
            {"names": [name.lower() for name in configs]},
        )
        existing_by_name = {row.name.lower(): row for row in rows}

    upserted = 0
    for name, agent_config in configs.items():
        agent_data = _build_agent_data(name, agent_config)
        existing = existing_by_name.get(name.lower())
        if existing is not None and not existing.is_system_agent:
            logger.warning(
                f"Skipping system agent '{name}' because a tenant agent uses that name",
                event="tenant_bootstrap.system_agent_name_taken",
                data={"agent_name": name, "tenant_agent_name": existing.name},
            )
            continue

        if existing is not None:
            if existing.metadata is not None:
                agent_data["metadata"] = {**existing.metadata, **agent_data["metadata"]}
            # Reflection and reasoning are tenant-owned after the system agent
            # is first materialized. Bootstrap continues converging code-owned
            # fields, but must not undo user choices made in Agent Configuration.
            agent_data["enable_reflection"] = existing.enable_reflection
            agent_data["retrieval_mode"] = existing.retrieval_mode
            agent_data["max_reflection_attempts"] = existing.max_reflection_attempts
            agent_data["reflection_model"] = existing.reflection_model
            agent_data["reflection_criteria"] = existing.reflection_criteria
            if (
                agent_config.tenant_configurable_llm
                and tenant_configurable_llm_from_metadata(existing.metadata)
                and existing.llm_config
            ):
                # A code opt-in makes the complete saved config tenant-owned.
                # Omitting the key from this upsert preserves that per-tenant choice.
                agent_data.pop("llm_config")
            else:
                _merge_tenant_owned_llm_config(name, agent_data, existing.llm_config)
        await db.upsert_agent(agent_data)
        upserted += 1

    return upserted


async def _delete_orphaned_system_agents(db: PostgreSQLDatabase) -> int:
    """Hard-delete system agent rows whose Python class no longer exists.

    Reconciliation convergence: when an implementation is removed from code,
    its DB row must go with it. FKs on ``agent_subagents``, ``agent_tools``,
    ``agent_knowledge_bases``, ``agent_skills``, ``agent_artifacts``, and
    ``prompt_configs`` cascade; ``conversations.agent_id`` is set to NULL by
    its own FK rule.
    """
    desired_names = list(AgentFactory.list_implementations().keys())
    if not desired_names:
        return 0

    async with db.async_session_factory() as session:
        result = await session.execute(
            text("DELETE FROM agents WHERE is_system_agent = true AND NOT (name = ANY(:names))"),
            {"names": desired_names},
        )
        await session.commit()
        return result.rowcount or 0


async def _report_reserved_attribution_name_collisions(db: PostgreSQLDatabase, tenant: str) -> int:
    """Report existing agents that collide with current or historical usage bars."""
    reserved_by_lookup_key = {name.lower(): name for name in RESERVED_USAGE_AGENT_NAMES}
    reserved_lookup_keys = sorted(reserved_by_lookup_key)
    async with db.async_session_factory() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT id, name, is_active FROM agents "
                    "WHERE lower(name) = ANY(:reserved_lookup_keys) ORDER BY name"
                ),
                {"reserved_lookup_keys": reserved_lookup_keys},
            )
        ).all()

    for row in rows:
        reserved_name = reserved_by_lookup_key[row.name.lower()]
        logger.warning(
            f"Tenant agent '{row.name}' collides with the reserved platform attribution bucket "
            f"'{reserved_name}'; platform usage is reported on this agent's bar until it is renamed",
            event="usage_attribution.reserved_name_collision",
            data={
                "tenant": tenant,
                "agent_id": str(row.id),
                "agent_name": row.name,
                "is_active": row.is_active,
                "reserved_name": reserved_name,
            },
        )
        safe_increment(
            "usage_attribution.reserved_name_collision",
            tags=[f"tenant:{tenant}", f"reserved_name:{reserved_name}"],
        )
    return len(rows)


async def _sync_relationships(db: PostgreSQLDatabase) -> int:
    """Sync agent_subagents from each sub-agent's declared parents.

    Each `@sub_agent(parents=...)` can list one or more parents. Parents may be
    main agents or other sub-agents — the relationship graph is arbitrary
    (multi-parent, nested) and the DB table is a plain (parent_id, child_id)
    many-to-many so all topologies are supported. Every declared name is a
    registered implementation (startup composition validation); an
    implementation with no active system row in this tenant is skipped with a
    warning. Edges between active system agents that code no longer declares
    are removed.
    """
    implementations = AgentFactory.list_implementations()
    parent_children: dict[str, set[str]] = {}
    for child_name, cls in implementations.items():
        if not issubclass(cls, SubAgentBase):
            continue
        for parent_name in cls._sub_agent_definition.parents:
            parent_children.setdefault(parent_name, set()).add(child_name)
    for parent_name, child_names in extension_contribution_registry.agent_relationship_defaults().items():
        parent_children.setdefault(parent_name, set()).update(child_names)
    for parent_name, child_names in extension_contribution_registry.agent_relationship_exclusions().items():
        if parent_name in parent_children:
            parent_children[parent_name].difference_update(child_names)

    async with db.async_session_factory() as session:
        rows = await session.execute(
            text(
                "SELECT name, id FROM agents WHERE name = ANY(:names) AND is_system_agent = true AND is_active = true"
            ),
            {"names": list(implementations)},
        )
        name_to_id = {row.name: row.id for row in rows}
        absent = sorted(
            {name for parent, children in parent_children.items() for name in (parent, *children)} - set(name_to_id)
        )
        if absent:
            logger.warning(
                f"Skipping sub-agent relationships of system agents with no active row in this tenant: {absent}",
                event="tenant_bootstrap.relationship_agents_absent",
                data={"agent_names": absent},
            )
        desired_edges = sorted(
            (name_to_id[parent_name], name_to_id[child_name])
            for parent_name, child_names in parent_children.items()
            if parent_name in name_to_id
            for child_name in child_names
            if child_name in name_to_id
        )
        edge_params = {
            "parent_ids": [parent_id for parent_id, _ in desired_edges],
            "child_ids": [child_id for _, child_id in desired_edges],
        }

        await acquire_locks(session, [agent_lock_key(str(agent_id)) for agent_id in name_to_id.values()])
        inserted = await session.execute(
            text(
                "INSERT INTO agent_subagents (parent_id, child_id, is_active) "
                "SELECT edge.parent_id, edge.child_id, true "
                "FROM unnest(CAST(:parent_ids AS text[]), CAST(:child_ids AS text[])) AS edge(parent_id, child_id) "
                "ON CONFLICT (parent_id, child_id) DO NOTHING"
            ),
            edge_params,
        )
        await session.execute(
            text(
                "DELETE FROM agent_subagents existing "
                "WHERE existing.parent_id = ANY(:system_agent_ids) AND existing.child_id = ANY(:system_agent_ids) "
                "AND NOT EXISTS (SELECT 1 FROM unnest(CAST(:parent_ids AS text[]), CAST(:child_ids AS text[])) "
                "AS edge(parent_id, child_id) "
                "WHERE edge.parent_id = existing.parent_id AND edge.child_id = existing.child_id)"
            ),
            {"system_agent_ids": list(name_to_id.values()), **edge_params},
        )
        await session.commit()
    return inserted.rowcount


async def _sync_sub_agent_counts(db: PostgreSQLDatabase) -> int:
    """Recompute denormalized sub-agent relationship counts on system agents; returns the number changed."""
    async with db.async_session_factory() as session:
        rows = await session.execute(text("SELECT id FROM agents WHERE is_system_agent = true"))
        agent_ids = [row.id for row in rows]
        if not agent_ids:
            return 0
        await acquire_locks(session, [agent_lock_key(agent_id) for agent_id in agent_ids])
        result = await session.execute(
            text(
                "UPDATE agents SET sub_agent_count = active.count FROM ("
                "SELECT agents.id, (SELECT COUNT(*) FROM agent_subagents"
                " WHERE agent_subagents.parent_id = agents.id AND agent_subagents.is_active = true) AS count"
                " FROM agents WHERE agents.id = ANY(:agent_ids)) AS active "
                "WHERE agents.id = active.id AND agents.sub_agent_count IS DISTINCT FROM active.count"
            ),
            {"agent_ids": agent_ids},
        )
        await session.commit()
        return result.rowcount or 0


async def _sync_prompt_defaults(db: PostgreSQLDatabase, tenant: str) -> int:
    """Backfill immutable prompt snapshots without changing existing agents."""
    implementations = AgentFactory.list_implementations()
    system_roles = {
        name: ExecutionType.SUB_AGENT.value if issubclass(agent_cls, SubAgentBase) else ExecutionType.AGENT.value
        for name, agent_cls in implementations.items()
    }
    synced = 0
    snapshot_block_ids: set[str] = set()
    async with db.async_session_factory() as session:
        selected = await session.execute(text("SELECT agents.id FROM agents WHERE agents.is_active = true"))
        agent_ids = [row.id for row in selected]
        await acquire_locks(session, [agent_lock_key(agent_id) for agent_id in agent_ids])
        # Prompt publication also uses parent row locks; take them before reading mutable prompt state.
        await session.execute(
            text(
                "SELECT agents.id FROM agents WHERE agents.id = ANY(:agent_ids) AND agents.is_active = true "
                "ORDER BY agents.id FOR UPDATE"
            ),
            {"agent_ids": agent_ids},
        )
        result = await session.execute(
            text(
                "SELECT agents.id, agents.name, agents.is_system_agent, prompt_configs.block_ids, "
                "prompt_configs.configuration_source "
                "FROM agents LEFT JOIN prompt_configs ON prompt_configs.agent_id = agents.id "
                "AND prompt_configs.user_id IS NULL WHERE agents.id = ANY(:agent_ids) "
                "AND agents.is_active = true ORDER BY agents.id"
            ),
            {"agent_ids": agent_ids},
        )
        agent_rows = result.all()
        prompt_rows = await db.list_prompt_blocks(include_all_owned=True, session=session)
        for row in agent_rows:
            if row.is_system_agent and row.name not in system_roles:
                raise ValueError(f"Active system agent {row.name!r} has no registered implementation")
            role = system_roles[row.name] if row.is_system_agent else ExecutionType.SUB_AGENT.value
            catalog_rows = (
                [block for block in prompt_rows if block.owner_agent_id != row.id]
                if row.configuration_source == "system_default"
                else prompt_rows
            )
            catalog = build_agent_prompt_block_catalog(
                agent_name=row.name,
                owner_agent_id=row.id,
                role=role,
                db_prompt_blocks=catalog_rows,
            )
            if row.block_ids is None and row.configuration_source is not None:
                raise ValueError(f"Agent {row.name!r} has a prompt configuration without block_ids")
            if row.block_ids is not None and row.configuration_source is None:
                raise ValueError(f"Agent {row.name!r} has block_ids without a configuration source")
            stored_block_ids = (
                None
                if row.block_ids is None
                else validate_prompt_block_ids(row.block_ids, field_name="prompt_configs.block_ids")
            )
            if stored_block_ids is None or row.configuration_source == "system_default":
                block_ids = default_prompt_block_ids(catalog, agent_name=row.name)
                configuration_source = "system_default"
            else:
                block_ids = stored_block_ids
                configuration_source = row.configuration_source
            snapshot_blocks = prompt_block_snapshots(catalog, block_ids)
            snapshot_block_ids.update(block["block_id"] for block in snapshot_blocks)
            synced += await db.seed_agent_prompt_snapshot_in_session(
                session,
                agent_id=row.id,
                block_ids=block_ids,
                snapshot_blocks=snapshot_blocks,
                actor_user_id=None,
                configuration_source=configuration_source,
            )
        await session.commit()
    await invalidate_prompt_block_caches(snapshot_block_ids, tenant_name=tenant)
    return synced


async def _seed_scheduled_jobs(db: PostgreSQLDatabase, tenant: str) -> int:
    """Seed the canonical per-tenant scheduled jobs when they do not yet exist.

    Inserts one row per composed code-defined job type,
    relying on the ``(tenant_id, job_type)`` unique constraint with
    ``ON CONFLICT DO NOTHING`` for race-safe idempotency under concurrent
    bootstraps. Existing rows — including operator edits to schedule/active/config
    — are owned by tenant admin flows and left untouched. ``next_run_at`` is
    seeded to the next cron occurrence so freshly bootstrapped tenants do not fire
    every job at once on deploy.
    """
    specs = get_scheduled_job_specs()
    rows = [
        {
            "job_type": spec["job_type"],
            "schedule": spec["schedule"],
            "timezone": spec["timezone"],
            "next_run_at": calculate_next_run(spec["schedule"], spec["timezone"]).isoformat(),
        }
        for spec in specs
    ]
    async with db.async_session_factory() as session:
        result = await session.execute(
            text(
                "INSERT INTO scheduled_jobs "
                "(id, tenant_id, job_type, schedule, timezone, active, next_run_at, created_at, updated_at) "
                "SELECT gen_random_uuid(), :tenant_id, spec.job_type, spec.schedule, spec.timezone, true, "
                "spec.next_run_at, now(), now() "
                "FROM jsonb_to_recordset(CAST(:job_specs AS jsonb)) AS spec("
                "job_type text, schedule text, timezone text, next_run_at timestamptz) "
                "ON CONFLICT (tenant_id, job_type) DO NOTHING "
                "RETURNING id"
            ),
            {"tenant_id": tenant, "job_specs": json.dumps(rows, separators=(",", ":"))},
        )
        seeded = len(result.all())
        await session.commit()
    return seeded


async def _sync_resource_catalog(db: PostgreSQLDatabase, tenant: str) -> tuple[int, int]:
    """Converge bundled skills and artifacts, their default grants, and the tools they require.

    Upserts the shipped defaults and retires removed system skills, grants
    each accepted default to its default agents and applies extension
    exclusions, then grants (and releases) every capability-required tool and
    refreshes the tenant's tool assignments and prompt-block cache. Returns
    the accepted skill and artifact counts.
    """
    skills, artifacts = await _upsert_resource_defaults(db)
    await _grant_default_resources(db, skills, artifacts)
    await sync_agent_tool_requirements(db)
    # The tool step snapshotted assignments before these requirement grants were written.
    await tool_registry.reload_tenant_assignments(db)
    invalidate_tenant_prompt_block_cache(tenant)
    return len(skills), len(artifacts)


async def _upsert_resource_defaults(db: PostgreSQLDatabase) -> tuple[list[SkillDefault], list[ArtifactDefault]]:
    """Upsert shipped skill and artifact defaults and retire system skills no longer shipped.

    Brand-templated skills are rendered against this tenant's brand profile and
    brand assets; the process-wide skill defaults keep their template text.
    Returns the defaults the tenant accepted: a default whose name a tenant
    resource already uses is skipped by ``sync_resource_defaults`` with a warning.
    """
    skill_defaults = load_skill_defaults()
    rendered_overrides: dict[str, RenderedSkill] = {}
    templated = [default for default in skill_defaults if default.is_templated]
    if templated:
        brand_profile = await get_brand_profile()
        brand_assets = await get_brand_assets()
        for default in templated:
            body, files = render_brand_skill(brand_profile, brand_assets, default)
            rendered_overrides[default.id] = RenderedSkill(body=body, files=files)

    skills, artifacts = await sync_resource_defaults(db, skill_defaults, load_artifact_defaults(), rendered_overrides)
    retired_skill_count = await _retire_removed_system_skills(db, active_skill_ids=[default.id for default in skills])
    if retired_skill_count:
        logger.info(f"Retired {retired_skill_count} removed system skill(s)")
    return skills, artifacts


async def _grant_default_resources(
    db: PostgreSQLDatabase, skills: list[SkillDefault], artifacts: list[ArtifactDefault]
) -> None:
    """Grant accepted defaults to their default agents, then apply extension exclusions.

    Bundled ``default_agents`` and extension artifact defaults name registered
    agents and shipped artifact types (composition validation). An extension
    default whose artifact type the tenant did not accept was already reported
    by ``sync_resource_defaults``.
    """
    artifact_ids_by_name = {default.name: default.id for default in artifacts}
    skill_grants = {(agent_name, default.id) for default in skills for agent_name in default.default_agents}
    artifact_grants = {(agent_name, default.id) for default in artifacts for agent_name in default.default_agents}
    artifact_grants |= {
        (agent_name, artifact_ids_by_name[artifact_name])
        for agent_name, artifact_names in extension_contribution_registry.agent_artifact_defaults().items()
        for artifact_name in artifact_names
        if artifact_name in artifact_ids_by_name
    }
    agent_names = {agent_name for agent_name, _ in skill_grants | artifact_grants}
    async with db.async_session_factory() as session:
        rows = await session.execute(
            text(
                "SELECT name, id FROM agents WHERE name = ANY(:names) AND is_system_agent = true AND is_active = true"
            ),
            {"names": sorted(agent_names)},
        )
        agent_ids = _system_agent_ids_by_name(rows)
    await db.assign_default_resources_if_absent(
        skill_assignments=_resolve_default_grants("skill", skill_grants, agent_ids),
        artifact_assignments=_resolve_default_grants("artifact", artifact_grants, agent_ids),
    )

    policies = extension_contribution_registry.resource_policies()
    await db.apply_resource_assignment_exclusions(
        skill_assignments=[
            (agent_name, skill_id_for(name))
            for (kind, name), policy in policies.items()
            if kind == "skill"
            for agent_name in policy.excluded_agents
        ],
        artifact_assignments=[
            (agent_name, artifact_id_for(name))
            for (kind, name), policy in policies.items()
            if kind == "artifact_type"
            for agent_name in policy.excluded_agents
        ],
    )


def _resolve_default_grants(
    kind: str, grants: set[tuple[str, str]], agent_ids: dict[str, str]
) -> list[tuple[str, str]]:
    """Resolve ``(agent name, resource id)`` grants to ``(agent id, resource id)``.

    A registered agent with no active system row in this tenant (a tenant
    agent holds its name, or the row is inactive) is tenant state: its grants
    are skipped with one warning.
    """
    skipped = sorted({agent_name for agent_name, _ in grants if agent_name not in agent_ids})
    if skipped:
        logger.warning(
            f"Skipping default {kind} grants for system agents with no active row in this tenant: {skipped}",
            event="tenant_bootstrap.default_grant_agents_absent",
            data={"kind": kind, "agent_names": skipped},
        )
    return sorted((agent_ids[agent_name], resource_id) for agent_name, resource_id in grants if agent_name in agent_ids)


async def _sync_guardrail_catalog(db: PostgreSQLDatabase, tenant: str) -> int:
    """Upsert code-declared guardrails into the tenant catalog + seed bindings.

    Registry analog of ``_sync_resource_catalog``: each guardrail definition is
    upserted into the ``guardrails`` table (code-owned metadata refreshed,
    tenant edits preserved) and seeded into ``agent_guardrails`` for every active
    agent. Prompt guardrails run for a conversation regardless of its root agent,
    so every agent is bound. Each binding is an agent-owned snapshot used by
    runtime enforcement.
    """
    definitions = load_guardrail_definitions()
    if not definitions:
        return 0

    model_policy = await get_tenant_llm_service().get_model_policy(tenant)

    async with db.async_session_factory() as session:
        rows = await session.execute(text("SELECT id FROM agents WHERE is_active = true"))
        agent_ids = [r.id for r in rows.fetchall()]

    # Upsert every catalog row before seeding any binding — assignments
    # reference guardrails.id, so the catalog must exist first. An LLM
    # guardrail's default model is its declared model when the tenant can run
    # it, else the first non-policy-native strict-schema model of the tenant
    # model waterfall. A guardrail no tenant model can evaluate is left out of
    # this convergence (its existing row is untouched) so the tenant still starts.
    synced: list[GuardrailDefinition] = []
    for definition in definitions:
        default_model = definition.default_model
        if definition.evaluator_type == "llm":
            if default_model not in get_available_guardrail_model_ids(model_policy):
                default_model = next(
                    (
                        model
                        for model in chat_model_waterfall(model_policy, (), require_json_schema=True)
                        if model not in GUARDRAIL_POLICY_NATIVE_MODELS
                    ),
                    None,
                )
            if default_model is None:
                logger.warning(
                    f"Skipping LLM guardrail {definition.slug!r}: the tenant has no model that can evaluate it",
                    event="tenant_bootstrap.guardrail_model_unavailable",
                    data={"tenant": tenant, "guardrail": definition.slug, "declared_model": definition.default_model},
                )
                continue
        await db.upsert_db_guardrail(
            id=definition.id,
            slug=definition.slug,
            label=definition.label,
            description=definition.description,
            stage=definition.stage,
            execution_mode=definition.execution_mode,
            evaluator_type=definition.evaluator_type,
            default_policy=definition.default_policy,
            default_model=default_model,
            default_config=definition.default_config,
            default_replacement_message=definition.default_replacement_message,
            cadence=definition.cadence,
        )
        synced.append(definition)

    # Seed all agents in one transaction and commit at this boundary; the
    # helper participates in the session without committing. Catalog upserts
    # above already committed, so the guardrails.id FK targets exist.
    if agent_ids:
        async with db.async_session_factory() as session:
            default_ids = [definition.id for definition in synced if definition.assigned_by_default]
            for offset in range(0, len(agent_ids), 256):
                await db.assign_guardrails_if_absent_in_session(session, agent_ids[offset : offset + 256], default_ids)
            await session.commit()

    return len(synced)


async def _retire_removed_system_skills(db: PostgreSQLDatabase, *, active_skill_ids: list[str]) -> int:
    """Deactivate bootstrap-owned skills no longer shipped by the current code, with their grants.

    An empty keep-set means no shipped skill was accepted; it never retires every system skill.
    """
    if not active_skill_ids:
        return 0

    async with db.async_session_factory() as session:
        result = await session.execute(
            text(
                """
                WITH stale AS (
                    UPDATE skills
                    SET is_active = false,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE is_system_skill = true
                      AND is_active = true
                      AND NOT (id = ANY(CAST(:active_skill_ids AS uuid[])))
                    RETURNING id
                ),
                retired_grants AS (
                    UPDATE agent_skills
                    SET is_active = false,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE skill_id IN (SELECT id FROM stale)
                      AND is_active = true
                )
                SELECT count(*) FROM stale
                """
            ),
            {"active_skill_ids": active_skill_ids},
        )
        retired_count = result.scalar_one()
        await session.commit()
        return retired_count


async def _initialize_budget_policies(db: PostgreSQLDatabase) -> None:
    defaults = snapshot_budget_policy_defaults()
    async with db.async_session_factory() as session:
        await initialize_budget_policies_in_session(session, defaults)
        await session.commit()


async def _register_code_definitions() -> None:
    """Load and validate the code-defined registries every later step reads.

    Configured extensions, agent implementations and tool modules are loaded,
    then the composition is validated, so later steps can treat every declared
    agent, tool, skill and artifact name as registered.
    """
    load_configured_extensions()
    AgentFactory.ensure_implementations_registered()
    import_tool_modules("tools")
    import_toolkit_modules()
    validate_composition(AgentFactory.list_implementations())


async def _sync_knowledge_bases(db: PostgreSQLDatabase, tenant: str) -> dict[str, int]:
    return await sync_system_kb_catalog(db, specs=await load_tenant_system_kb_specs(tenant))


async def bootstrap_tenant(db: PostgreSQLDatabase) -> BootstrapResult:
    """Ensure a tenant DB contains current system agents, tools, KBs, and relationships.

    Idempotent. Level-triggered (compares desired vs actual, not events).
    Safe to call on every startup and first-request-per-tenant. Steps run in
    order; the first failing step raises ``TenantBootstrapError`` and the
    remaining steps do not run. When another catalog converger held the tenant's
    KB lock, the remaining steps still run and ``TenantBootstrapDeferred`` is
    raised at the end so the caller retries.
    """
    tenant = get_current_tenant()
    if tenant is None:
        raise RuntimeError("Tenant bootstrap requires a current tenant")

    steps: tuple[tuple[str, Callable[[], Awaitable[Any]]], ...] = (
        ("tenant database", lambda: _assert_tenant_database(db, tenant)),
        ("code definitions", _register_code_definitions),
        ("system agents", lambda: _upsert_system_agents(db)),
        ("budget policies", lambda: _initialize_budget_policies(db)),
        ("orphaned system agents", lambda: _delete_orphaned_system_agents(db)),
        ("relationships", lambda: _sync_relationships(db)),
        ("tools", lambda: tool_registry.sync_system_tools_to_db(db)),
        ("resource catalog", lambda: _sync_resource_catalog(db, tenant)),
        ("knowledge bases", lambda: _sync_knowledge_bases(db, tenant)),
        ("guardrails", lambda: _sync_guardrail_catalog(db, tenant)),
        ("sub-agent counts", lambda: _sync_sub_agent_counts(db)),
        ("prompt snapshots", lambda: _sync_prompt_defaults(db, tenant)),
        ("scheduled jobs", lambda: _seed_scheduled_jobs(db, tenant)),
    )
    outcomes: dict[str, Any] = {}
    for step, run in steps:
        try:
            outcomes[step] = await run()
        except Exception as exc:  # noqa: BLE001 - every step failure is re-raised naming the step
            logger.error(
                f"Tenant bootstrap for '{tenant}' failed at step '{step}': {exc}",
                event="tenant_bootstrap.step_failed",
                data={"tenant": tenant, "step": step, "error_type": type(exc).__name__},
            )
            raise TenantBootstrapError(tenant, step, exc) from exc

    kb_stats = outcomes["knowledge bases"]
    if kb_stats["skipped_locked"]:
        raise TenantBootstrapDeferred(tenant)

    skills_synced, artifacts_synced = outcomes["resource catalog"]
    result = BootstrapResult(
        agents_upserted=outcomes["system agents"],
        orphans_deleted=outcomes["orphaned system agents"],
        relationships_synced=outcomes["relationships"],
        tools_synced=outcomes["tools"],
        kbs_synced=kb_stats["kbs_upserted"],
        skills_synced=skills_synced,
        artifacts_synced=artifacts_synced,
        guardrails_synced=outcomes["guardrails"],
        counts_updated=outcomes["sub-agent counts"],
        prompt_defaults_seeded=outcomes["prompt snapshots"],
        scheduled_jobs_seeded=outcomes["scheduled jobs"],
    )

    try:
        result.reserved_name_collisions = await _report_reserved_attribution_name_collisions(db, tenant)
    except Exception as exc:  # noqa: BLE001 - reporting must never block tenant bootstrap
        logger.warning(f"Tenant bootstrap: reserved name check failed: {exc}")

    logger.info(
        f"Tenant bootstrap: {result.agents_upserted} agents upserted, "
        f"{result.orphans_deleted} orphans deleted, "
        f"{result.relationships_synced} relationships, {result.tools_synced} tool sync changes, "
        f"{result.kbs_synced} KBs, "
        f"{result.skills_synced} skills, {result.artifacts_synced} artifacts, "
        f"{result.guardrails_synced} guardrails, "
        f"{result.prompt_defaults_seeded} prompt defaults, "
        f"{result.scheduled_jobs_seeded} scheduled jobs, "
        f"{result.reserved_name_collisions} reserved-name collisions"
    )
    return result
