"""
Tenant bootstrap — idempotent convergence of code-defined system data into a tenant DB.

Follows the Kubernetes reconciliation loop pattern (level-triggered, idempotent):
- Read desired state from code (decorators, registries, specs)
- Read actual state from DB
- Converge actual → desired via idempotent upserts

Called on every startup for the pre-warmed tenant and lazily on first request
for all other tenants. Safe to call repeatedly.

Every step owns its transactions (QRY-1 boundary): a step commits before the next one
starts, so a failing step leaves the earlier steps' convergence in place.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
import json
from typing import TYPE_CHECKING, Any, cast
import uuid

from sqlalchemy import CursorResult, Row, text

from agentflow_core.agent_tool_requirements import sync_agent_tool_requirements
from agentflow_core.agents.agent_factory import AgentFactory
from agentflow_core.agents.sub_agent import SubAgent as SubAgentBase
from agentflow_core.artifacts.defaults import ArtifactDefault, artifact_id_for, load_artifact_defaults
from agentflow_core.bootstrap.agent_control_defaults import converge_agent_control_approvals
from agentflow_core.bootstrap.composition import composed_agent_relationships, validate_composition
from agentflow_core.bootstrap.resource_catalog import RenderedSkill, sync_resource_defaults
from agentflow_core.bootstrap.tenant_tools import tenant_tools
from agentflow_core.budget.contributed_context import snapshot_budget_policy_defaults
from agentflow_core.budget.policy_initialization import initialize_budget_policies_in_session
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.catalog.agent_mapping import tenant_configurable_llm_from_metadata
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.config.agent_identity import is_main_agent_name
from agentflow_core.connections.workspace_keys import converge_platform_api_keys
from agentflow_core.content_sources.first_party import BRAND_MODULE, first_party_enabled
from agentflow_core.database.catalog_locks import acquire_locks, agent_lock_key
from agentflow_core.database.connection import get_current_tenant
from agentflow_core.database.prompt_store import PromptStore
from agentflow_core.execution_contract import ExecutionType
from agentflow_core.extensions.contributions import extension_contribution_registry
from agentflow_core.extensions.loader import load_configured_extensions
from agentflow_core.first_party.brand import brand_profile_service
from agentflow_core.first_party.brand.brand_profile_service import validate_brand_rendering
from agentflow_core.first_party.brand.rendering import render_brand_skill
from agentflow_core.guardrails.catalog import default_guardrail_model
from agentflow_core.guardrails.catalog_store import GuardrailCatalogStore
from agentflow_core.guardrails.definition import GuardrailDefinition
from agentflow_core.guardrails.definitions import load_guardrail_definitions
from agentflow_core.knowledge.system_kbs import load_tenant_system_kb_specs, sync_system_kb_catalog
from agentflow_core.llm.llm_config import (
    TENANT_OWNED_SYSTEM_AGENT_LLM_CONFIG_KEYS,
    build_llm_config,
)
from agentflow_core.llm.model_registry import get_model_spec
from agentflow_core.llm.reasoning import (
    configured_llm_reasoning,
    resolve_reasoning,
)
from agentflow_core.memory.reembed_job import queue_memory_reembed_if_needed
from agentflow_core.models.agent_models import TENANT_CONFIGURABLE_LLM_METADATA_KEY, AgentConfig
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.metrics import safe_increment
from agentflow_core.observability.usage_context import RESERVED_USAGE_AGENT_NAMES
from agentflow_core.prompts.block_registry import invalidate_tenant_prompt_block_cache
from agentflow_core.prompts.block_selection import filter_db_prompt_blocks_for_agent, registered_prompt_block_overrides
from agentflow_core.prompts.catalog import (
    build_prompt_block_catalog,
    default_prompt_block_ids,
    prompt_block_snapshots,
    unavailable_runtime_ids,
)
from agentflow_core.prompts.prompt_config_service import invalidate_prompt_block_caches
from agentflow_core.security.redaction import exception_log_data
from agentflow_core.settings.tenant_config_store import get_persisted_brand_assets
from agentflow_core.skills.defaults import SkillDefault, load_skill_defaults, skill_id_for
from agentflow_core.tenant_models.tenant_llm_service import get_tenant_llm_service, install_model_resolution
from agentflow_core.tools.discovery import import_tool_modules
from agentflow_core.utils.db_session import session_scope
from agentflow_core.utils.prompt_validation import validate_prompt_block_ids
from agentflow_core.utils.scheduled_job_time import calculate_next_run
from agentflow_core.workers.scheduled_job_catalog import get_scheduled_job_specs

install_model_resolution()

logger = get_logger()

if TYPE_CHECKING:
    from agentflow_core.database.base import PromptBlockData, PromptBlockDefinition
    from agentflow_core.database.postgresql import PostgreSQLSessionPool
    from agentflow_core.database.prompt_store import PromptSnapshotSeed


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
    reserved_name_collisions: int | None = None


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
        "is_system_agent": True,
        "is_active": True,
        "voice": config.voice,
        "style": config.style,
        "verbosity": config.verbosity,
        "llm_config": build_llm_config(config.llm_config),
        "max_turns": config.max_turns,
        "metadata": metadata,
    }
    if config.id is not None:
        agent_data["agent_id"] = config.id
    return agent_data


def _merge_tenant_owned_llm_config(name: str, agent_data: dict[str, Any], existing_llm_config: Any) -> None:
    """Carry the tenant's reasoning choice onto the code-owned ``llm_config``.

    Reasoning is tenant-owned on system agents; every other key converges from
    code. A model change that cannot honour a saved choice refuses convergence;
    bootstrap must never replace that choice with a model default.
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
        reasoning = configured_llm_reasoning(merged)
        # A code-owned config without a model resolves its model per run; the
        # saved reasoning is then checked against that model at dispatch.
        if reasoning is not None and model is not None:
            resolve_reasoning(reasoning, get_model_spec(model))
        agent_data["llm_config"] = build_llm_config(merged)
    except ValueError as exc:
        raise ValueError(
            f"System agent '{name}' has saved reasoning incompatible with code-owned model '{model}'. "
            "Keep a compatible model or explicitly update the tenant's reasoning before retrying bootstrap."
        ) from exc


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


async def _assert_tenant_database(db: PostgreSQLSessionPool, tenant: str) -> None:
    """Fail unless ``db`` is connected to the current tenant's database.

    AgentFlow's isolation boundary is database-per-tenant (the database name is
    the tenant name), so tenant tables carry no tenant_id column and every
    bootstrap query relies on this connection being the tenant's own.
    """
    async with session_scope(db, None) as session:
        database_name = await session.scalar(text("SELECT current_database()"))
    if database_name != tenant:
        raise RuntimeError(f"Tenant bootstrap received database {database_name!r} while current tenant is {tenant!r}")


async def _upsert_system_agents(db: PostgreSQLSessionPool) -> int:
    """Upsert all registered system agent implementations into the DB.

    A tenant-created agent that already holds a system agent's name keeps it;
    that system agent is skipped with a warning.
    """
    configs: dict[str, AgentConfig] = {}
    for name, cls in AgentFactory.list_implementations().items():
        agent_config = cls._agent_config
        if agent_config is None:
            raise ValueError(f"System agent {name!r} has no @agent or @sub_agent configuration")
        if is_main_agent_name(name) and agent_config.tenant_configurable_llm:
            raise ValueError(f"System agent {name!r} cannot opt into tenant-configurable llm_config")
        configs[name] = agent_config

    async with session_scope(db, None) as session:
        rows = await session.execute(
            text(
                "SELECT name, is_system_agent, extra_metadata AS metadata, llm_config "
                "FROM agents WHERE lower(name) = ANY(:names)"
            ),
            {"names": [name.lower() for name in configs]},
        )
        existing_by_name = {row.name.lower(): row for row in rows}

    prepared: list[dict[str, Any]] = []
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
            # Retrieval and reasoning are tenant-owned after the system agent
            # is first materialized. Bootstrap continues converging code-owned
            # fields, but must not undo user choices made in Agent Configuration.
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
        prepared.append(agent_data)

    # Validate every saved choice before converging any of this catalog's agent rows.
    await AgentDefinitionStore(db).upsert_agents(prepared, preserve_system_overrides=True)
    return len(prepared)


async def _report_reserved_attribution_name_collisions(db: PostgreSQLSessionPool, tenant: str) -> int:
    """Report existing agents that collide with current or historical usage bars."""
    reserved_by_lookup_key = {name.lower(): name for name in RESERVED_USAGE_AGENT_NAMES}
    reserved_lookup_keys = sorted(reserved_by_lookup_key)
    async with session_scope(db, None) as session:
        rows = (
            await session.execute(
                text(
                    "SELECT id, name, archived_at IS NULL AS is_active FROM agents "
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


async def _sync_relationships(db: PostgreSQLSessionPool) -> int:
    """Sync agent_subagents from each sub-agent's declared parents.

    Each `@sub_agent(parents=...)` can list one or more parents. Parents may be
    main agents or other sub-agents — the relationship graph supports multiple
    roots, multiple parents and nesting, but not cycles. Every declared name is a
    registered implementation (startup composition validation); an
    implementation with no active system row in this tenant is skipped with a
    warning. Edges between active system agents that code no longer declares
    are removed.
    """
    implementations = AgentFactory.list_implementations()
    parent_children = composed_agent_relationships(implementations)

    async with session_scope(db, None) as session:
        rows = await session.execute(
            text(
                "SELECT name, id FROM agents "
                "WHERE name = ANY(:names) AND is_system_agent = true AND archived_at IS NULL"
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
                "INSERT INTO agent_subagents (parent_id, child_id) "
                "SELECT edge.parent_id, edge.child_id "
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
    return cast(CursorResult[Any], inserted).rowcount


async def _sync_sub_agent_counts(db: PostgreSQLSessionPool) -> int:
    """Recompute denormalized sub-agent relationship counts on system agents; returns the number changed."""
    async with session_scope(db, None) as session:
        rows = await session.execute(text("SELECT id FROM agents WHERE is_system_agent = true"))
        agent_ids = [row.id for row in rows]
        if not agent_ids:
            return 0
        await acquire_locks(session, [agent_lock_key(agent_id) for agent_id in agent_ids])
        result = await session.execute(
            text(
                "UPDATE agents SET sub_agent_count = active.count FROM ("
                "SELECT agents.id, (SELECT COUNT(*) FROM agent_subagents"
                " WHERE agent_subagents.parent_id = agents.id AND agent_subagents.archived_at IS NULL) AS count"
                " FROM agents WHERE agents.id = ANY(:agent_ids)) AS active "
                "WHERE agents.id = active.id AND agents.sub_agent_count IS DISTINCT FROM active.count"
            ),
            {"agent_ids": agent_ids},
        )
        await session.commit()
        return cast(CursorResult[Any], result).rowcount or 0


def _prompt_snapshot_seeds(
    agent_rows: Sequence[Row[Any]], prompt_rows: Sequence[PromptBlockDefinition], system_roles: dict[str, str]
) -> list[PromptSnapshotSeed]:
    """Derive the same desired snapshots for preflight and locked convergence."""
    # Bootstrap has no caller scope. Preserve each agent's existing private snapshots
    # with their ownership intact, but never seed scoped shared definitions into other agents.
    shared = []
    owned: dict[str, dict[str, PromptBlockDefinition]] = {}
    for block in prompt_rows:
        if block.owner_agent_id is not None:
            owned.setdefault(block.owner_agent_id, {})[block.name] = block
        elif block.owner_scope is None:
            shared.append(block)
    seeds: list[PromptSnapshotSeed] = []
    for row in agent_rows:
        if row.is_system_agent and row.name not in system_roles:
            # Another release or extension may own this persisted agent during a rolling deployment.
            continue
        role = system_roles[row.name] if row.is_system_agent else ExecutionType.SUB_AGENT.value
        rows = {
            block.name: block for block in filter_db_prompt_blocks_for_agent(shared, row.name, include_unavailable=True)
        }
        if row.configuration_source != "system_default":
            rows.update(owned.get(row.id, {}))
        catalog_rows = list(rows.values())
        catalog = build_prompt_block_catalog(
            agent_name=row.name,
            role=role,
            db_prompt_blocks=catalog_rows,
            prompt_block_overrides=registered_prompt_block_overrides(catalog_rows),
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
            # Preserve the original selection if an extension disappeared. Never overwrite it
            # with a partial snapshot or block startup for unrelated agents.
            if missing := unavailable_runtime_ids(catalog, stored_block_ids):
                logger.warning(
                    "Saved prompt needs repair in Prompt Builder",
                    event="tenant_bootstrap.unavailable_runtime_blocks",
                    data={"agent_id": row.id, "block_ids": sorted(missing)},
                )
                continue
            block_ids = stored_block_ids
            configuration_source = cast(str, row.configuration_source)
        snapshot_blocks = prompt_block_snapshots(catalog, block_ids)
        seeds.append(
            {
                "agent_id": row.id,
                "block_ids": block_ids,
                "snapshot_blocks": snapshot_blocks,
                "actor_user_id": None,
                "configuration_source": configuration_source,
            }
        )
    return seeds


def _prompt_snapshot_is_current(
    seed: PromptSnapshotSeed, agent_row: Row[Any], owned: dict[str, PromptBlockData]
) -> bool:
    if agent_row.block_ids is None or (
        agent_row.configuration_source == "system_default" and agent_row.block_ids != seed["block_ids"]
    ):
        return False
    fields = ("description", "message", "type", "mode", "scope", "tags", "order", "ttl", "body")
    return all(
        block["block_id"] in owned
        and owned[block["block_id"]].available
        and all(getattr(owned[block["block_id"]], field) == block[field] for field in fields)
        for block in seed["snapshot_blocks"]
    )


# Active agents with their shared (user-less) prompt config: every user agent and the system agents still in code.
_PROMPT_SNAPSHOT_CANDIDATES = text("""
    SELECT agents.id, agents.name, agents.is_system_agent, prompt_configs.block_ids,
           prompt_configs.configuration_source
    FROM agents LEFT JOIN prompt_configs ON prompt_configs.agent_id = agents.id AND prompt_configs.user_id IS NULL
    WHERE agents.archived_at IS NULL
      AND (agents.is_system_agent IS NOT TRUE OR agents.name = ANY(:system_names))
""")
# The same projection, reread for the changed agents once their locks are held.
_PROMPT_SNAPSHOT_AGENTS = text("""
    SELECT agents.id, agents.name, agents.is_system_agent, prompt_configs.block_ids,
           prompt_configs.configuration_source
    FROM agents LEFT JOIN prompt_configs ON prompt_configs.agent_id = agents.id AND prompt_configs.user_id IS NULL
    WHERE agents.archived_at IS NULL AND agents.id = ANY(:agent_ids)
    ORDER BY agents.id
""")


async def _sync_prompt_defaults(db: PostgreSQLSessionPool, tenant: str) -> int:
    """Converge changed snapshots, leaving already-current agents free of publication locks."""
    implementations = AgentFactory.list_implementations()
    system_roles = {
        name: ExecutionType.SUB_AGENT.value if issubclass(agent_cls, SubAgentBase) else ExecutionType.AGENT.value
        for name, agent_cls in implementations.items()
    }
    # One coherent, nonlocking snapshot is the no-op linearization point. Changed candidates are reread below.
    async with session_scope(db, None) as session:
        await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        agent_rows = (
            await session.execute(
                _PROMPT_SNAPSHOT_CANDIDATES,
                {"system_names": list(system_roles)},
            )
        ).all()
        if not agent_rows:
            return 0
        prompt_rows = await PromptStore(db).list_prompt_blocks(include_all_owned=True, session=session)
        seeds = _prompt_snapshot_seeds(agent_rows, prompt_rows, system_roles)
        owned: dict[str, dict[str, PromptBlockData]] = {row.id: {} for row in agent_rows}
        for block in prompt_rows:
            if block.owner_agent_id in owned:
                owned[block.owner_agent_id][block.name] = block
        rows_by_id = {row.id: row for row in agent_rows}
        agent_ids = [
            seed["agent_id"]
            for seed in seeds
            if not _prompt_snapshot_is_current(seed, rows_by_id[seed["agent_id"]], owned[seed["agent_id"]])
        ]
    if not agent_ids:
        return 0
    # Prompt caches are invalidated only after this transaction commits.
    async with session_scope(db, None) as session:
        await acquire_locks(session, [agent_lock_key(agent_id) for agent_id in agent_ids])
        # Publication and concurrent bootstrap must finish before deriving any changed agent's desired state.
        await session.execute(
            text(
                "SELECT agents.id FROM agents WHERE agents.id = ANY(:agent_ids) AND agents.archived_at IS NULL "
                "ORDER BY agents.id FOR UPDATE"
            ),
            {"agent_ids": agent_ids},
        )
        agent_rows = (
            await session.execute(
                _PROMPT_SNAPSHOT_AGENTS,
                {"agent_ids": agent_ids},
            )
        ).all()
        prompt_rows = await PromptStore(db).list_prompt_blocks(include_all_owned=True, session=session)
        seeds = _prompt_snapshot_seeds(agent_rows, prompt_rows, system_roles)
        synced = await PromptStore(db).seed_agent_prompt_snapshots_in_session(session, seeds)
        await session.commit()
    await invalidate_prompt_block_caches(
        {block["block_id"] for seed in seeds for block in seed["snapshot_blocks"]}, tenant_name=tenant
    )
    return synced


async def _seed_scheduled_jobs(db: PostgreSQLSessionPool, tenant: str) -> int:
    """Seed the canonical per-tenant scheduled jobs when they do not yet exist.

    Inserts one row per composed code-defined job type,
    relying on the ``job_type`` unique constraint with
    ``ON CONFLICT DO NOTHING`` for race-safe idempotency under concurrent
    bootstraps. Existing rows — including operator edits to schedule/active/config
    — are owned by tenant admin flows and left untouched. ``next_run_at`` is
    seeded to the next cron occurrence so freshly bootstrapped tenants do not fire
    every job at once on deploy.
    """
    specs = get_scheduled_job_specs(tenant)
    rows = [
        {
            "job_type": spec["job_type"],
            "schedule": spec["schedule"],
            "timezone": spec["timezone"],
            "next_run_at": calculate_next_run(spec["schedule"], spec["timezone"]).isoformat(),
        }
        for spec in specs
    ]
    async with session_scope(db, None) as session:
        result = await session.execute(
            text(
                "INSERT INTO scheduled_jobs "
                "(id, job_type, schedule, timezone, active, next_run_at, created_at, updated_at) "
                "SELECT gen_random_uuid(), spec.job_type, spec.schedule, spec.timezone, true, "
                "spec.next_run_at, now(), now() "
                "FROM jsonb_to_recordset(CAST(:job_specs AS jsonb)) AS spec("
                "job_type text, schedule text, timezone text, next_run_at timestamptz) "
                "ON CONFLICT (job_type) DO NOTHING "
                "RETURNING id"
            ),
            {"job_specs": json.dumps(rows, separators=(",", ":"))},
        )
        seeded = len(result.all())
        await session.commit()
    return seeded


async def _sync_resource_catalog(db: PostgreSQLSessionPool, tenant: str) -> tuple[int, int]:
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

    await converge_agent_control_approvals()
    # The tool step snapshotted assignments before these requirement grants were written.
    await tenant_tools.reload_tenant_assignments(db)
    invalidate_tenant_prompt_block_cache(tenant)
    return len(skills), len(artifacts)


async def _upsert_resource_defaults(db: PostgreSQLSessionPool) -> tuple[list[SkillDefault], list[ArtifactDefault]]:
    """Upsert shipped skill and artifact defaults and retire system skills no longer shipped.

    Brand-templated skills are rendered against this tenant's brand profile and
    brand assets; the process-wide skill defaults keep their template text.
    Returns the defaults the tenant accepted: a default whose name a tenant
    resource already uses is skipped by ``sync_resource_defaults`` with a warning.
    """

    validate_brand_rendering()
    skill_defaults = load_skill_defaults()
    rendered_overrides: dict[str, RenderedSkill] = {}
    templated = [default for default in skill_defaults if default.is_templated]
    if templated:
        brand_profile = await brand_profile_service.get_persisted_brand_profile()
        brand_assets = await get_persisted_brand_assets()
        for default in templated:
            body, files = render_brand_skill(brand_profile, brand_assets, default)
            rendered_overrides[default.id] = RenderedSkill(body=body, files=files)

    skills, artifacts = await sync_resource_defaults(db, skill_defaults, load_artifact_defaults(), rendered_overrides)
    # Keep grants as durable user intent while an optional managed skill is unavailable.
    unavailable = (
        [skill_id_for("brand")]
        if not first_party_enabled(BRAND_MODULE) and not any(default.name == "brand" for default in skill_defaults)
        else []
    )
    retired_skill_count = await _retire_removed_system_skills(
        db, active_skill_ids=[default.id for default in skills], unavailable_skill_ids=unavailable
    )
    if retired_skill_count:
        logger.info(f"Retired {retired_skill_count} removed system skill(s)")
    return skills, artifacts


async def _grant_default_resources(
    db: PostgreSQLSessionPool, skills: list[SkillDefault], artifacts: list[ArtifactDefault]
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
    policies = extension_contribution_registry.resource_policies()
    visual_ids = [
        default.id
        for default in artifacts
        if default.name in {"chart", "table"} and ("artifact_type", default.name) not in policies
    ]
    async with session_scope(db, None) as session:
        rows = await session.execute(
            text(
                "SELECT name, id FROM agents "
                "WHERE name = ANY(:names) AND is_system_agent = true AND archived_at IS NULL"
            ),
            {"names": sorted(agent_names)},
        )
        agent_ids = _system_agent_ids_by_name(rows)
        # Cover agents predating visuals and those still on the previous creation template.
        # An archived link records a removal, and a newer agent may have selected nothing.
        legacy_visuals = await session.execute(
            text("""
                SELECT a.id, v.id::text FROM agents a
                CROSS JOIN artifacts v
                WHERE NOT a.is_system_agent AND a.archived_at IS NULL
                  AND v.id = ANY(CAST(:ids AS uuid[])) AND v.available AND v.archived_at IS NULL
                  AND (a.created_at < v.created_at OR a.id IN (
                      SELECT j.agent_id FROM agent_artifacts j JOIN artifacts t ON t.id = j.artifact_id
                      WHERE j.archived_at IS NULL GROUP BY j.agent_id
                      HAVING array_agg(t.name::text ORDER BY t.name) = ARRAY['html_canvas', 'report', 'spreadsheet']
                  ))
                  AND NOT EXISTS (
                      SELECT 1 FROM agent_artifacts j WHERE j.agent_id = a.id AND j.artifact_id = v.id
                  )
            """),
            {"ids": visual_ids},
        )
    await AgentCatalogStore(db).assign_default_resources_if_absent(
        skill_assignments=_resolve_default_grants("skill", skill_grants, agent_ids),
        artifact_assignments=_resolve_default_grants("artifact", artifact_grants, agent_ids)
        + [(agent_id, visual_id) for agent_id, visual_id in legacy_visuals],
    )

    await AgentCatalogStore(db).apply_resource_assignment_exclusions(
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


async def _sync_guardrail_catalog(db: PostgreSQLSessionPool, tenant: str) -> int:
    """Converge the code-declared guardrails into the tenant catalog in one statement.

    Code-owned metadata and defaults are refreshed and tenant edits preserved. A guardrail's default model is
    resolved by :func:`default_guardrail_model`; a guardrail no tenant model can evaluate is left out of this
    convergence (its existing row is untouched) so the tenant still starts. Agents receive guardrails only by
    explicit assignment, so no instance is written here.
    """
    model_policy = await get_tenant_llm_service().get_model_policy(tenant)
    synced: list[tuple[GuardrailDefinition, str | None]] = []
    for definition in load_guardrail_definitions():
        default_model = default_guardrail_model(model_policy, definition.default_model)
        if default_model is None:
            logger.warning(
                f"Skipping guardrail {definition.slug!r}: the tenant has no model that can evaluate it",
                event="tenant_bootstrap.guardrail_model_unavailable",
                data={"tenant": tenant, "guardrail": definition.slug, "declared_model": definition.default_model},
            )
            continue
        synced.append((definition, default_model))
    await GuardrailCatalogStore(db).upsert_db_guardrails(synced)
    return len(synced)


async def _retire_removed_system_skills(
    db: PostgreSQLSessionPool, *, active_skill_ids: list[str], unavailable_skill_ids: list[str] | tuple[str, ...] = ()
) -> int:
    """Deactivate bootstrap-owned skills no longer shipped by the current code, with their grants.

    An empty keep-set never retires every system skill. Explicitly unavailable optional
    skills retain their grants so re-enabling the contribution restores prior user decisions.
    """
    if not active_skill_ids and not unavailable_skill_ids:
        return 0

    async with session_scope(db, None) as session:
        result = await session.execute(
            text(
                """
                WITH stale AS (
                    UPDATE skills
                    SET archived_at = CURRENT_TIMESTAMP,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE is_system_skill = true
                      AND archived_at IS NULL
                      AND ((:has_active AND NOT (id = ANY(CAST(:active_skill_ids AS uuid[]))))
                           OR id = ANY(CAST(:unavailable_skill_ids AS uuid[])))
                    RETURNING id
                ),
                retired_grants AS (
                    UPDATE agent_skills
                    SET archived_at = CURRENT_TIMESTAMP,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE skill_id IN (SELECT id FROM stale)
                      AND NOT (skill_id = ANY(CAST(:unavailable_skill_ids AS uuid[])))
                      AND archived_at IS NULL
                )
                SELECT count(*) FROM stale
                """
            ),
            {
                "active_skill_ids": active_skill_ids,
                "has_active": bool(active_skill_ids),
                "unavailable_skill_ids": list(unavailable_skill_ids),
            },
        )
        retired_count = result.scalar_one()
        await session.commit()
        return retired_count


async def _initialize_budget_policies(db: PostgreSQLSessionPool) -> None:
    defaults = snapshot_budget_policy_defaults()
    async with session_scope(db, None) as session:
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
    import_tool_modules()
    validate_composition(AgentFactory.list_implementations())


async def _sync_knowledge_bases(db: PostgreSQLSessionPool, tenant: str) -> dict[str, int]:
    return await sync_system_kb_catalog(db, specs=await load_tenant_system_kb_specs(tenant), tenant=tenant)


async def _sync_platform_api_keys(db: PostgreSQLSessionPool, tenant: str) -> tuple[list[str], list[str]]:
    """Offer the workspace each API-key provider's platform key exactly while this deployment configures it."""
    async with session_scope(db, None) as session:
        added, removed = await converge_platform_api_keys(session)
        await session.commit()
    if added or removed:
        logger.info(
            "Converged platform keys",
            event="tenant_bootstrap.platform_keys",
            data={"tenant": tenant, "added": added, "removed": removed},
        )
    return added, removed


BootstrapStep = Callable[[], Awaitable[Any]]
"""One tenant bootstrap step, already bound to its database and tenant."""

RESERVED_NAME_REPORT_STEP = "reserved-name report"
"""Name of the best-effort report that runs after the bootstrap steps; its failure is logged, not raised."""


async def bootstrap_tenant(
    db: PostgreSQLSessionPool,
    *,
    step_overrides: Mapping[str, BootstrapStep] | None = None,
) -> BootstrapResult:
    """Ensure a tenant DB contains current system agents, tools, KBs, and relationships.

    Idempotent. Level-triggered (compares desired vs actual, not events).
    Safe to call on every startup and first-request-per-tenant. Steps run in
    order; the first failing step raises ``TenantBootstrapError`` and the
    remaining steps do not run. When another catalog converger held the tenant's
    KB lock, the remaining steps still run and ``TenantBootstrapDeferred`` is
    raised at the end so the caller retries.

    ``step_overrides`` replaces steps by the name ``TenantBootstrapError`` reports
    (or ``RESERVED_NAME_REPORT_STEP``) so a caller can isolate the steps it is
    exercising. An unknown name raises ``ValueError``. Production callers pass none.
    """
    tenant = get_current_tenant()
    if tenant is None:
        raise RuntimeError("Tenant bootstrap requires a current tenant")

    steps: tuple[tuple[str, Callable[[], Awaitable[Any]]], ...] = (
        ("tenant database", lambda: _assert_tenant_database(db, tenant)),
        ("code definitions", _register_code_definitions),
        ("system agents", lambda: _upsert_system_agents(db)),
        ("budget policies", lambda: _initialize_budget_policies(db)),
        ("relationships", lambda: _sync_relationships(db)),
        ("tools", lambda: tenant_tools.sync_system_tools_to_db(db)),
        ("platform keys", lambda: _sync_platform_api_keys(db, tenant)),
        ("resource catalog", lambda: _sync_resource_catalog(db, tenant)),
        ("knowledge bases", lambda: _sync_knowledge_bases(db, tenant)),
        ("guardrails", lambda: _sync_guardrail_catalog(db, tenant)),
        ("sub-agent counts", lambda: _sync_sub_agent_counts(db)),
        ("prompt snapshots", lambda: _sync_prompt_defaults(db, tenant)),
        ("scheduled jobs", lambda: _seed_scheduled_jobs(db, tenant)),
        ("memory embeddings", lambda: queue_memory_reembed_if_needed(tenant)),
    )
    overrides: Mapping[str, BootstrapStep] = step_overrides if step_overrides is not None else {}
    unknown_steps = set(overrides) - {step for step, _run in steps} - {RESERVED_NAME_REPORT_STEP}
    if unknown_steps:
        raise ValueError(f"Unknown tenant bootstrap steps: {sorted(unknown_steps)}")
    outcomes: dict[str, Any] = {}
    for step, run in steps:
        try:
            outcomes[step] = await overrides.get(step, run)()
        except Exception as exc:  # noqa: BLE001 - every step failure is re-raised naming the step
            logger.error(
                "Tenant bootstrap step failed",
                event="tenant_bootstrap.step_failed",
                data={"tenant": tenant, "step": step, **exception_log_data(exc)},
            )
            raise TenantBootstrapError(tenant, step, exc) from exc

    kb_stats = outcomes["knowledge bases"]
    if kb_stats["skipped_locked"]:
        raise TenantBootstrapDeferred(tenant)

    skills_synced, artifacts_synced = outcomes["resource catalog"]
    result = BootstrapResult(
        agents_upserted=outcomes["system agents"],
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
        report = overrides.get(
            RESERVED_NAME_REPORT_STEP, lambda: _report_reserved_attribution_name_collisions(db, tenant)
        )
        result.reserved_name_collisions = await report()
    # allow[ERR-5/broad-catch-no-traceback:sensitive-message]: the probe's error text stays out of bootstrap logs
    except Exception as exc:  # noqa: BLE001 - reporting must never block tenant bootstrap
        logger.warning(
            "Tenant bootstrap: reserved-name collision report unavailable",
            event="tenant_bootstrap.reserved_name_report_failed",
            data={"tenant": tenant, "error_type": type(exc).__name__},
        )

    logger.info(
        f"Tenant bootstrap: {result.agents_upserted} agents upserted, "
        f"{result.orphans_deleted} orphans deleted, "
        f"{result.relationships_synced} relationships, {result.tools_synced} tool sync changes, "
        f"{result.kbs_synced} KBs, "
        f"{result.skills_synced} skills, {result.artifacts_synced} artifacts, "
        f"{result.guardrails_synced} guardrails, "
        f"{result.prompt_defaults_seeded} prompt defaults, "
        f"{result.scheduled_jobs_seeded} scheduled jobs, "
        f"{result.reserved_name_collisions if result.reserved_name_collisions is not None else 'unknown'} "
        "reserved-name collisions"
    )
    return result
