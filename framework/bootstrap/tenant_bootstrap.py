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

import asyncio
from dataclasses import dataclass, field
import json
from typing import TYPE_CHECKING, Any
import uuid

from asyncpg.exceptions import DataError as AsyncPGDataError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from config.settings import DEFAULT_MAX_REFLECTION_ATTEMPTS, DEFAULT_MAX_TURNS
from framework.agents.agent_factory import AgentFactory
from framework.agents.sub_agent import SubAgent as SubAgentBase
from framework.llm.model_registry import (
    TENANT_OWNED_SYSTEM_AGENT_LLM_CONFIG_KEYS,
    ReasoningNotSupportedError,
    build_llm_config,
    configured_llm_reasoning,
    get_model_spec,
    resolve_reasoning,
)
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import TENANT_CONFIGURABLE_LLM_METADATA_KEY
from framework.models.enums import ExecutionType
from framework.observability.metrics import safe_increment
from framework.observability.usage_context import RESERVED_USAGE_AGENT_NAMES
from framework.services.execution_guard import acquire_locks, agent_lock_key

logger = get_logger()

if TYPE_CHECKING:
    from framework.knowledge.system_kbs import SystemKBSpec

# SYSTEM_KB_SPECS is a module-level global that we clear + re-populate per
# tenant. If two tenant bootstraps interleave, one tenant's clear() can wipe
# the other's just-registered specs before the caller snapshots them. Serialize
# the clear → register → snapshot block behind a lock.
_SYSTEM_KB_SYNC_LOCK = asyncio.Lock()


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
    deferred: bool = False
    # Errors mean the tenant is not ready; warnings are non-critical cleanup/default-sync failures.
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


class TenantBootstrapError(RuntimeError):
    """Raised when tenant bootstrap converges only partially."""

    def __init__(self, result: BootstrapResult):
        self.result = result
        super().__init__("Tenant bootstrap failed: " + "; ".join(result.errors))


class TenantBootstrapDeferred(RuntimeError):
    """Raised when tenant provisioning must retry transient catalog contention."""

    retry_after_seconds = 5

    def __init__(self, tenant: str):
        self.tenant = tenant
        super().__init__(f"Tenant bootstrap for '{tenant}' is waiting for catalog convergence")


def _build_llm_config(config: dict[str, Any]) -> dict[str, Any]:
    llm_config = config.get("llm_config") or {}
    if config.get("top_p") is not None:
        llm_config["top_p"] = config["top_p"]
    if config.get("frequency_penalty") is not None:
        llm_config["frequency_penalty"] = config["frequency_penalty"]
    if config.get("presence_penalty") is not None:
        llm_config["presence_penalty"] = config["presence_penalty"]
    return build_llm_config(llm_config)


def _build_agent_data(name: str, config: dict[str, Any]) -> dict[str, Any]:
    """Build an ``agents`` row dict from a registered name + its dumped decorator config."""
    tenant_configurable_llm = config.get("tenant_configurable_llm", False)
    if not isinstance(tenant_configurable_llm, bool):
        raise ValueError(f"{TENANT_CONFIGURABLE_LLM_METADATA_KEY} must be a boolean")
    metadata: dict[str, Any] = {TENANT_CONFIGURABLE_LLM_METADATA_KEY: tenant_configurable_llm}
    if config.get("label") is not None:
        metadata["label"] = config["label"]
    if config.get("icon_color") is not None:
        metadata["icon_color"] = config["icon_color"]

    agent_data: dict[str, Any] = {
        "name": name,
        "description": config.get("description", f"System agent: {name}"),
        "icon": config.get("icon") or "cpu_chip",
        "icon_type": config.get("icon_type", "heroicon"),
        "is_system_agent": True,
        "is_active": True,
        "voice": config.get("voice", "default"),
        "style": config.get("style", "default"),
        "verbosity": config.get("verbosity", "medium"),
        "retrieval_mode": config.get("retrieval_mode", "both"),
        "enable_reflection": config.get("enable_reflection", False),
        "llm_config": _build_llm_config(config),
        "max_turns": config.get("max_turns", DEFAULT_MAX_TURNS),
        "max_reflection_attempts": config.get("max_reflection_attempts", DEFAULT_MAX_REFLECTION_ATTEMPTS),
        "reflection_model": config.get("reflection_model"),
        "image_generation_model": config.get("image_generation_model"),
        "reflection_criteria": config.get("reflection_criteria"),
    }
    agent_data["metadata"] = metadata
    agent_id = config.get("id")
    if agent_id:
        agent_data["agent_id"] = agent_id
    return agent_data


# Metadata keys an admin owns once the agent row exists. Bootstrap re-runs on
# every deploy and converges code-owned fields, but it must never undo a tenant
# choice — the same contract the reflection columns get in ``_upsert_system_agents``.
_TENANT_OWNED_AGENT_METADATA_KEYS = ("require_approval",)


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
    model = merged["model"]
    try:
        reasoning = configured_llm_reasoning(merged)
        if reasoning is not None:
            resolve_reasoning(reasoning, get_model_spec(model))
        agent_data["llm_config"] = build_llm_config(merged)
    except (ReasoningNotSupportedError, ValueError) as exc:
        logger.warning(
            f"Dropped saved reasoning for system agent '{name}': not valid for code-owned model '{model}'",
            event="tenant_bootstrap.system_agent_reasoning_dropped",
            data={"agent_name": name, "model": model, "saved": tenant_owned, "error": str(exc)},
        )


def _merge_existing_agent_metadata(agent_data: dict[str, Any], existing: Any) -> None:
    desired_metadata = agent_data.get("metadata")
    if not isinstance(desired_metadata, dict):
        return
    existing_metadata = getattr(existing, "metadata", None) if existing else None
    if isinstance(existing_metadata, dict) and existing_metadata:
        merged = {**existing_metadata, **desired_metadata}
        for key in _TENANT_OWNED_AGENT_METADATA_KEYS:
            if key in existing_metadata:
                merged[key] = existing_metadata[key]
        agent_data["metadata"] = merged


async def _get_existing_agent_row_by_name(db: Any, name: str) -> Any | None:
    """Return raw agent fields needed by bootstrap without validating llm_config."""
    async with db.async_session_factory() as session:
        result = await session.execute(
            text(
                "SELECT is_system_agent, extra_metadata AS metadata, llm_config, enable_reflection, retrieval_mode, "
                "max_reflection_attempts, reflection_model, image_generation_model, reflection_criteria "
                "FROM agents WHERE lower(name) = lower(:name)"
            ),
            {"name": name},
        )
        return result.one_or_none()


def _system_agent_ids_by_name(rows: Any) -> dict[str, str]:
    """Map system agent names to ids, refusing rows no grant contract covers.

    Default resource grants write through these ids into uuid-typed resource
    bindings, so a malformed id does not degrade — it crashes the seeding
    INSERT as an untraceable asyncpg cast error and bricks the whole tenant
    bootstrap. Every production writer mints UUID agent ids, but ``agents.id``
    is varchar and bootstrap's upsert keys system agents by name, so a stray
    slug-id row that claims a system agent's name (toolkit import, fixture
    leftovers) gets adopted as that agent. Name ambiguity itself cannot occur:
    ``uq_agents_name_ci`` makes names case-insensitively unique.

    Raising ``RuntimeError`` here rides the resource-catalog sync's existing
    error handling into ``BootstrapResult.errors`` — the same terminal outcome
    the downstream cast error produced, but naming the row to fix.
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
    except (ValueError, AttributeError, TypeError):
        return False
    return True


def _configured_database_name(db: Any) -> str | None:
    config = getattr(db, "config", None)
    connection_string = getattr(config, "connection_string", None)
    if not isinstance(connection_string, str) or not connection_string:
        return None

    try:
        from sqlalchemy.engine.url import make_url
        from sqlalchemy.exc import ArgumentError

        return make_url(connection_string).database
    except (ArgumentError, ValueError, TypeError):
        return None


def _assert_tenant_scoped_database(db: Any) -> None:
    """Fail if bootstrap receives a DB connection for a different tenant.

    AgentFlow's isolation boundary is database-per-tenant, so tenant tables do
    not carry a tenant_id column. Resource-assignment queries below are safe
    only because ``db.async_session_factory`` is bound to the current tenant's
    database.
    """
    from framework.database.connection import get_current_tenant, validate_tenant_name

    current_tenant = get_current_tenant()
    if not current_tenant:
        return

    database_name = _configured_database_name(db)
    if database_name and validate_tenant_name(database_name) != current_tenant:
        raise RuntimeError(
            f"Tenant bootstrap received database {database_name!r} while current tenant is {current_tenant!r}"
        )


async def _upsert_system_agents(db: Any) -> int:
    """Upsert all registered system agent implementations into the DB."""
    upserted = 0

    for name, cls in AgentFactory.list_implementations().items():
        # Dynamically-registered classes or those missing an @agent/@sub_agent
        # decorator may not carry ``_agent_config``; skip them loudly rather
        # than crashing the whole bootstrap with AttributeError.
        agent_config = getattr(cls, "_agent_config", None)
        if agent_config is None:
            logger.warning(f"System agent '{name}' has no _agent_config; skipping upsert")
            continue
        tenant_configurable_llm = getattr(agent_config, "tenant_configurable_llm", False)
        if not isinstance(tenant_configurable_llm, bool):
            raise ValueError(f"{TENANT_CONFIGURABLE_LLM_METADATA_KEY} must be a boolean")
        if tenant_configurable_llm and not issubclass(cls, SubAgentBase):
            raise ValueError(f"System agent {name!r} cannot opt into tenant-configurable llm_config")

        agent_data = _build_agent_data(name, agent_config.model_dump())
        existing = await _get_existing_agent_row_by_name(db, name)
        if existing and not existing.is_system_agent:
            continue

        if existing:
            _merge_existing_agent_metadata(agent_data, existing)
            # Reflection and reasoning are tenant-owned after the system agent
            # is first materialized. Bootstrap continues converging code-owned
            # fields, but must not undo user choices made in Agent Configuration.
            agent_data["enable_reflection"] = existing.enable_reflection
            agent_data["retrieval_mode"] = existing.retrieval_mode
            agent_data["max_reflection_attempts"] = existing.max_reflection_attempts
            agent_data["reflection_model"] = existing.reflection_model
            agent_data["image_generation_model"] = existing.image_generation_model
            agent_data["reflection_criteria"] = existing.reflection_criteria
            if agent_data["metadata"][TENANT_CONFIGURABLE_LLM_METADATA_KEY] is True and existing.llm_config:
                # A code opt-in makes the complete saved config tenant-owned.
                # Omitting the key from this upsert preserves that per-tenant choice.
                agent_data.pop("llm_config")
            else:
                _merge_tenant_owned_llm_config(name, agent_data, existing.llm_config)
        await db.upsert_agent(agent_data)
        upserted += 1

    return upserted


async def _delete_orphaned_system_agents(db: Any) -> int:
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


async def _report_reserved_attribution_name_collisions(db: Any) -> int:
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

    if not rows:
        return 0

    from framework.database.connection import get_current_tenant

    tenant = get_current_tenant() or ""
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


async def _sync_relationships(db: Any) -> int:
    """Sync agent_subagents from each sub-agent's declared parents.

    Each `@sub_agent(parents=...)` can list one or more parents. Parents may be
    main agents or other sub-agents — the relationship graph is arbitrary
    (multi-parent, nested) and the DB table is a plain (parent_id, child_id)
    many-to-many so all topologies are supported.
    """
    implementations = AgentFactory.list_implementations()
    if not implementations:
        return 0

    parent_children: dict[str, set[str]] = {}
    for child_name, cls in implementations.items():
        if not issubclass(cls, SubAgentBase):
            continue
        for parent_name in getattr(cls, "_parent_agent_names", []):
            parent_children.setdefault(parent_name, set()).add(child_name)

    from framework.extensions.contributions import extension_contribution_registry

    for parent_name, child_names in extension_contribution_registry.agent_relationship_defaults().items():
        parent_children.setdefault(parent_name, set()).update(child_names)
    for parent_name, child_names in extension_contribution_registry.agent_relationship_exclusions().items():
        if parent_name in parent_children:
            parent_children[parent_name].difference_update(child_names)

    all_names: set[str] = set(implementations)
    for parent_name, child_names in parent_children.items():
        all_names.add(parent_name)
        all_names.update(child_names)

    synced = 0
    async with db.async_session_factory() as session:
        rows = await session.execute(
            text(
                "SELECT name, id FROM agents WHERE name = ANY(:names) AND is_system_agent = true AND is_active = true"
            ),
            {"names": list(all_names)},
        )
        name_to_id = {r.name: r.id for r in rows}

        # Build the desired set of (parent_id, child_id) edges from code.
        desired_edges: set[tuple[Any, Any]] = set()
        for parent_name, child_names in parent_children.items():
            parent_id = name_to_id.get(parent_name)
            if not parent_id:
                continue
            for child_name in child_names:
                child_id = name_to_id.get(child_name)
                if child_id:
                    desired_edges.add((parent_id, child_id))

        await acquire_locks(
            session,
            [agent_lock_key(str(agent_id)) for agent_id in name_to_id.values()],
        )

        # Insert missing edges (idempotent).
        for parent_id, child_id in desired_edges:
            result = await session.execute(
                text(
                    "INSERT INTO agent_subagents (parent_id, child_id, is_active) "
                    "VALUES (:parent_id, :child_id, true) "
                    "ON CONFLICT (parent_id, child_id) DO NOTHING"
                ),
                {"parent_id": parent_id, "child_id": child_id},
            )
            synced += result.rowcount or 0

        # Prune orphaned edges between code-managed system agents. This covers
        # children whose final parent was removed from code while preserving any
        # future user-managed relationships outside the system-agent set.
        system_agent_ids = list(name_to_id.values())
        if system_agent_ids:
            existing_rows = await session.execute(
                text(
                    "SELECT parent_id, child_id FROM agent_subagents "
                    "WHERE parent_id = ANY(:system_agent_ids) AND child_id = ANY(:system_agent_ids)"
                ),
                {"system_agent_ids": system_agent_ids},
            )
            stale = [
                (row.parent_id, row.child_id)
                for row in existing_rows
                if (row.parent_id, row.child_id) not in desired_edges
            ]
            for parent_id, child_id in stale:
                await session.execute(
                    text("DELETE FROM agent_subagents WHERE parent_id = :parent_id AND child_id = :child_id"),
                    {"parent_id": parent_id, "child_id": child_id},
                )

        await session.commit()
    return synced


async def _sync_sub_agent_counts(db: Any) -> int:
    """Recompute denormalized sub-agent relationship counts on system agents."""
    async with db.async_session_factory() as session:
        rows = await session.execute(text("SELECT id FROM agents WHERE is_system_agent = true"))
        agent_ids = [row.id for row in rows]
        if not agent_ids:
            return 0
        await acquire_locks(session, [agent_lock_key(agent_id) for agent_id in agent_ids])
        result = await session.execute(
            text(
                "UPDATE agents SET sub_agent_count = (SELECT COUNT(*) FROM agent_subagents"
                " WHERE agent_subagents.parent_id = agents.id"
                " AND agent_subagents.is_active = true) "
                "WHERE is_system_agent = true AND id = ANY(:agent_ids)"
            ),
            {"agent_ids": agent_ids},
        )
        await session.commit()
        return result.rowcount or 0


async def _sync_tenant_tools(db: Any) -> int:
    """Converge decorator-defined system tools before denormalized counts run."""
    from framework.registry import tool_registry

    return await tool_registry.sync_system_tools_to_db(db)


async def _sync_prompt_defaults(db: Any) -> int:
    """Backfill immutable prompt snapshots without changing existing agents."""
    from framework.prompts.catalog import (
        build_agent_prompt_block_catalog,
        default_prompt_block_ids,
        prompt_block_snapshots,
    )
    from framework.prompts.configuration import validate_prompt_block_ids
    from framework.prompts.db_blocks import prompt_block_data_to_dict
    from framework.services.prompt_config_service import (
        invalidate_prompt_block_caches,
        require_prompt_cache_tenant_name,
    )

    tenant_name = require_prompt_cache_tenant_name()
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
        prompt_rows = [
            prompt_block_data_to_dict(block)
            for block in await db.list_prompt_blocks(include_all_owned=True, session=session)
        ]
        for row in agent_rows:
            if row.is_system_agent and row.name not in system_roles:
                raise ValueError(f"Active system agent {row.name!r} has no registered implementation")
            role = system_roles[row.name] if row.is_system_agent else ExecutionType.SUB_AGENT.value
            catalog_rows = (
                [block for block in prompt_rows if block["owner_agent_id"] != row.id]
                if row.configuration_source == "system_default"
                else prompt_rows
            )
            catalog = build_agent_prompt_block_catalog(
                agent_name=row.name,
                owner_agent_id=row.id,
                role=role,
                db_prompt_blocks=catalog_rows,
            )
            if row.configuration_source == "system_default":
                if row.block_ids is None:
                    raise ValueError(f"Agent {row.name!r} has a prompt configuration without block_ids")
                validate_prompt_block_ids(row.block_ids, field_name="prompt_configs.block_ids")
                block_ids = default_prompt_block_ids(catalog, agent_name=row.name)
                configuration_source = "system_default"
            elif row.block_ids is None:
                if row.configuration_source is not None:
                    raise ValueError(f"Agent {row.name!r} has a prompt configuration without block_ids")
                block_ids = default_prompt_block_ids(catalog, agent_name=row.name)
                configuration_source = "system_default"
            else:
                if row.configuration_source is None:
                    raise ValueError(f"Agent {row.name!r} has block_ids without a configuration source")
                block_ids = validate_prompt_block_ids(row.block_ids, field_name="prompt_configs.block_ids")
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
    await invalidate_prompt_block_caches(snapshot_block_ids, tenant_name=tenant_name)
    return synced


async def _seed_scheduled_jobs(db: Any) -> int:
    """Seed the canonical per-tenant scheduled jobs when they do not yet exist.

    Inserts one row per composed code-defined job type,
    relying on the ``(tenant_id, job_type)`` unique constraint with
    ``ON CONFLICT DO NOTHING`` for race-safe idempotency under concurrent
    bootstraps. Existing rows — including operator edits to schedule/active/config
    — are owned by tenant admin flows and left untouched. ``next_run_at`` is
    seeded to the next cron occurrence so freshly bootstrapped tenants do not fire
    every job at once on deploy.
    """
    from framework.database.connection import get_current_tenant
    from framework.utils.scheduled_job_time import calculate_next_run
    from framework.workers.scheduled_job_handlers import get_scheduled_job_specs

    tenant_id = get_current_tenant()
    if not tenant_id:
        raise RuntimeError("Cannot seed scheduled jobs without a current tenant")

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
            {"tenant_id": tenant_id, "job_specs": json.dumps(rows, separators=(",", ":"))},
        )
        seeded = len(result.all())
        await session.commit()
    return seeded


async def _sync_resource_catalog(db: Any) -> tuple[int, int]:
    """Upsert framework-shipped skills + artifacts and connect them to default agents.

    Each default has a deterministic UUID keyed on its name, so the upsert is
    stable across processes and tenants.
    """
    _assert_tenant_scoped_database(db)

    from config.settings import AGENTFLOW_STRICT_DISCOVERY
    from framework.artifacts.defaults import load_artifact_defaults
    from framework.database.connection import get_current_tenant
    from framework.extensions.contributions import extension_contribution_registry
    from framework.prompts.block_registry import invalidate_tenant_prompt_block_cache
    from framework.skills.defaults import load_skill_defaults

    skill_defaults = load_skill_defaults(strict=AGENTFLOW_STRICT_DISCOVERY)
    artifact_defaults = load_artifact_defaults(strict=AGENTFLOW_STRICT_DISCOVERY)

    # Render any templated skills against the tenant's brand_profile and
    # tenant_config brand-asset URLs before upsert. Static skills pass
    # through unchanged. Done once per bootstrap so we make a single
    # profile + assets fetch even when multiple templates land later.
    # Use a per-skill render cache instead of mutating SkillDefault in
    # place so a future change that caches/reuses ``load_skill_defaults``
    # output can't accidentally render already-rendered template text.
    rendered_overrides: dict[str, tuple[str, dict[str, str]]] = {}
    templated_skills = [d for d in skill_defaults if d.is_templated]
    if templated_skills:
        from framework.services.brand_profile_service import get_brand_profile
        from framework.services.brand_template_renderer import render_brand_skill
        from framework.services.tenant_config_service import get_brand_assets

        brand_profile = await get_brand_profile()
        brand_assets = await get_brand_assets()
        for default in templated_skills:
            rendered_overrides[default.id] = render_brand_skill(brand_profile, brand_assets, default)

    needed = {n for d in skill_defaults for n in d.default_agents}
    needed |= {n for d in artifact_defaults for n in d.default_agents}
    extension_artifact_defaults = extension_contribution_registry.agent_artifact_defaults()
    needed |= set(extension_artifact_defaults)
    name_to_agent_id: dict[str, str] = {}
    if needed:
        async with db.async_session_factory() as session:
            tenant_database = get_current_tenant() or _configured_database_name(db)
            lookup_sql = (
                "SELECT name, id FROM agents WHERE name = ANY(:names) AND is_system_agent = true AND is_active = true"
            )
            lookup_params: dict[str, Any] = {"names": list(needed)}
            if tenant_database:
                lookup_sql += " AND current_database() = :tenant_id"
                lookup_params["tenant_id"] = tenant_database

            # Tenant filter for this lookup: AgentFlow uses database-per-tenant
            # tables, so ``agents`` has no tenant_id column. The current tenant
            # id is the database name; ``current_database() = :tenant_id`` makes
            # that boundary explicit before resource assignments are read.
            rows = await session.execute(
                text(lookup_sql),
                lookup_params,
            )
            name_to_agent_id = _system_agent_ids_by_name(rows)

    from framework.bootstrap.resource_catalog import sync_resource_defaults

    synced_skill_defaults, synced_artifact_defaults = await sync_resource_defaults(
        db, skill_defaults, artifact_defaults, rendered_overrides
    )
    retired_skill_count = await _retire_removed_system_skills(
        db, active_skill_ids=[default.id for default in synced_skill_defaults]
    )
    if retired_skill_count:
        logger.info(f"Retired {retired_skill_count} removed system skill(s)")

    skill_grants: list[tuple[str, str]] = []
    for default in synced_skill_defaults:
        for agent_name in default.default_agents:
            agent_id = name_to_agent_id.get(agent_name)
            if agent_id:
                skill_grants.append((agent_id, default.id))
            else:
                logger.warning(
                    f"Skipping default skill grant for '{default.name}': system agent '{agent_name}' not found"
                )
    artifact_grants = {
        (agent_name, default.id) for default in synced_artifact_defaults for agent_name in default.default_agents
    }
    artifacts_by_name = {default.name: default for default in synced_artifact_defaults}
    artifacts_by_id = {default.id: default for default in synced_artifact_defaults}
    for agent_name, artifact_names in extension_artifact_defaults.items():
        for artifact_name in artifact_names:
            default = artifacts_by_name.get(artifact_name)
            if default is not None:
                artifact_grants.add((agent_name, default.id))

    resolved_artifact_grants: list[tuple[str, str]] = []
    for agent_name, artifact_id in sorted(artifact_grants):
        default = artifacts_by_id[artifact_id]
        agent_id = name_to_agent_id.get(agent_name)
        if agent_id:
            resolved_artifact_grants.append((agent_id, artifact_id))
        else:
            logger.warning(
                f"Skipping default artifact grant for '{default.name}': system agent '{agent_name}' not found"
            )
    await db.assign_default_resources_if_absent(
        skill_assignments=skill_grants,
        artifact_assignments=resolved_artifact_grants,
    )
    from framework.artifacts.defaults import artifact_id_for
    from framework.skills.defaults import skill_id_for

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
    # Tools, skills, artifacts and default assignments are now converged, so
    # the dependency graph can grant (and release) every capability-required tool.
    from framework.services.agent_tool_requirements import sync_agent_tool_requirements

    await sync_agent_tool_requirements(db)
    # The tool sync snapshotted assignments before these requirement grants were written.
    from framework.registry import tool_registry

    await tool_registry.reload_tenant_assignments(db)
    invalidate_tenant_prompt_block_cache(get_current_tenant())

    return len(synced_skill_defaults), len(synced_artifact_defaults)


async def _sync_guardrail_catalog(db: Any) -> int:
    """Upsert code-declared guardrails into the tenant catalog + seed bindings.

    Registry analog of ``_sync_resource_catalog``: each guardrail definition is
    upserted into the ``guardrails`` table (code-owned metadata refreshed,
    tenant edits preserved) and seeded into ``agent_guardrails`` for every active
    agent. Prompt guardrails run for a conversation regardless of its root agent,
    so binding to all agents is the faithful behavior-preserving default. The
    Each binding is an agent-owned snapshot used by runtime enforcement.
    """
    _assert_tenant_scoped_database(db)

    from framework.guardrails.definitions import load_guardrail_definitions

    definitions = load_guardrail_definitions()
    if not definitions:
        return 0

    from framework.database.connection import get_current_tenant
    from framework.services.tenant_llm_service import (
        TenantModelPolicy,
        TenantModelPolicyError,
        get_tenant_llm_service,
        resolve_guardrail_model_from_policy,
    )

    tenant = get_current_tenant()
    model_policy: TenantModelPolicy | None = None
    if tenant:
        model_policy = await get_tenant_llm_service().get_model_policy(tenant)

    async with db.async_session_factory() as session:
        rows = await session.execute(text("SELECT id FROM agents WHERE is_active = true"))
        agent_ids = [r.id for r in rows.fetchall()]

    # Upsert every catalog row before seeding any binding — assignments
    # reference guardrails.id, so the catalog must exist first.
    for definition in definitions:
        default_model = definition.default_model
        if definition.evaluator_type == "llm":
            try:
                if model_policy is None:
                    raise TenantModelPolicyError(
                        "the tenant has no model policy from which to select a strict JSON-schema model"
                    )
                default_model = resolve_guardrail_model_from_policy(
                    model_policy,
                    definition.default_model,
                    tenant_id=tenant,
                )
            except TenantModelPolicyError as exc:
                # Catalog convergence is metadata synchronization, not guardrail
                # execution. Preserve the code-declared model so admins can see
                # and repair the unavailable configuration without making the
                # entire tenant unable to start. Runtime evaluation still
                # validates every active binding against the live tenant policy.
                logger.warning(
                    f"Keeping declared model for unavailable LLM guardrail {definition.slug!r}: {exc}",
                    event="tenant_bootstrap.guardrail_model_unavailable",
                    data={
                        "tenant": tenant,
                        "guardrail": definition.slug,
                        "declared_model": definition.default_model,
                        "error_type": type(exc).__name__,
                    },
                )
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

    # Seed all agents in one transaction and commit at this boundary; the
    # helper participates in the session without committing. Catalog upserts
    # above already committed, so the guardrails.id FK targets exist.
    if agent_ids:
        async with db.async_session_factory() as session:
            default_ids = [definition.id for definition in definitions if definition.assigned_by_default]
            for offset in range(0, len(agent_ids), 256):
                await db.assign_guardrails_if_absent_in_session(session, agent_ids[offset : offset + 256], default_ids)
            await session.commit()

    return len(definitions)


async def _retire_removed_system_skills(db: Any, *, active_skill_ids: list[str]) -> int:
    """Deactivate bootstrap-owned skills no longer shipped by the current code."""
    # An empty keep-set means discovery found no code-owned system skills to
    # retire against. Never translate that into "retire every system skill."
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
                      AND cardinality(CAST(:active_skill_ids AS uuid[])) > 0
                      AND NOT (id = ANY(CAST(:active_skill_ids AS uuid[])))
                    RETURNING id
                ),
                retired_grants AS (
                    UPDATE agent_skills
                    SET is_active = false,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE skill_id IN (SELECT id FROM stale)
                      AND is_active = true
                    RETURNING skill_id
                )
                SELECT
                    (SELECT count(*) FROM stale) AS retired_count,
                    (SELECT count(*) FROM retired_grants) AS retired_grant_count
                """
            ),
            {"active_skill_ids": active_skill_ids},
        )
        retired_count = int(result.scalar() or 0)
        await session.commit()
        return retired_count


async def load_tenant_system_kb_specs(tenant_name: str) -> list[SystemKBSpec]:
    """Load a tenant-scoped snapshot of system KB specs.

    Dynamic KB templates may depend on tenant DB state, but the global registry
    they populate is process-wide. Keep DB reads outside the lock and hold the
    lock only around the in-memory apply/snapshot step.
    """
    from inspect import iscoroutinefunction

    from framework.bootstrap.seed_kbs import apply_seed_kbs, load_seed_kb_kwargs
    from framework.knowledge.system_kbs import SYSTEM_KB_SPECS

    seed_kwargs = await load_seed_kb_kwargs(tenant_name)
    if iscoroutinefunction(apply_seed_kbs):
        raise RuntimeError("apply_seed_kbs must remain synchronous and in-memory; load tenant DB state before the lock")

    async with _SYSTEM_KB_SYNC_LOCK:
        # apply_seed_kbs is synchronous and in-memory; load_seed_kb_kwargs above
        # resolves tenant DB reads before the process-wide registry lock is held.
        apply_seed_kbs(seed_kwargs)
        return list(SYSTEM_KB_SPECS.values())


async def _initialize_budget_policies(db: Any) -> None:
    from framework.budget.policy_initialization import initialize_budget_policies_in_session
    from framework.extensions import load_configured_extensions, snapshot_budget_policy_defaults

    load_configured_extensions()
    defaults = snapshot_budget_policy_defaults()
    async with db.async_session_factory() as session:
        await initialize_budget_policies_in_session(session, defaults)
        await session.commit()


async def bootstrap_tenant(db: Any) -> BootstrapResult:
    """Ensure a tenant DB contains current system agents, tools, KBs, and relationships.

    Idempotent. Level-triggered (compares desired vs actual, not events).
    Safe to call on every startup and first-request-per-tenant.
    """
    result = BootstrapResult()
    _assert_tenant_scoped_database(db)

    try:
        AgentFactory.ensure_implementations_registered()
        result.agents_upserted = await _upsert_system_agents(db)
    except (RuntimeError, ValueError, OSError) as e:
        result.errors.append(f"Agent upsert failed: {e}")
        logger.warning(f"Tenant bootstrap: agent upsert failed: {e}")

    try:
        await _initialize_budget_policies(db)
    except (RuntimeError, ValueError, OSError, SQLAlchemyError, AsyncPGDataError) as e:
        result.errors.append(f"Budget policy initialization failed: {e}")
        logger.warning(f"Tenant bootstrap: budget policy initialization failed: {e}")

    try:
        result.orphans_deleted = await _delete_orphaned_system_agents(db)
    except (RuntimeError, ValueError, OSError, SQLAlchemyError) as e:
        result.warnings.append(f"Orphan cleanup failed: {e}")
        logger.warning(f"Tenant bootstrap: orphan cleanup failed: {e}")

    try:
        result.reserved_name_collisions = await _report_reserved_attribution_name_collisions(db)
    except Exception as e:  # noqa: BLE001 - reporting must never block tenant bootstrap
        result.warnings.append(f"Reserved attribution name check failed: {e}")
        logger.warning(f"Tenant bootstrap: reserved name check failed: {e}")

    try:
        result.relationships_synced = await _sync_relationships(db)
    except (RuntimeError, ValueError, OSError) as e:
        result.errors.append(f"Relationship sync failed: {e}")
        logger.warning(f"Tenant bootstrap: relationship sync failed: {e}")

    try:
        result.tools_synced = await _sync_tenant_tools(db)
    except (RuntimeError, ValueError, OSError, SQLAlchemyError) as e:
        result.errors.append(f"Tool sync failed: {e}")
        logger.warning(f"Tenant bootstrap: tool sync failed: {e}")

    # Retire removed system skills before KB convergence validates active resource dependencies.
    try:
        result.skills_synced, result.artifacts_synced = await _sync_resource_catalog(db)
    except (RuntimeError, ValueError, OSError, SQLAlchemyError, AsyncPGDataError) as e:
        result.errors.append(f"Resource catalog sync failed: {e}")
        logger.warning(f"Tenant bootstrap: resource catalog sync failed: {e}")

    try:
        from framework.database.connection import get_current_tenant
        from framework.knowledge.system_kbs import sync_system_kb_catalog

        tenant_specs = await load_tenant_system_kb_specs(get_current_tenant() or "")
        kb_stats = await sync_system_kb_catalog(db, specs=tenant_specs)
        result.kbs_synced = kb_stats.get("kbs_upserted", 0)
        if kb_stats.get("skipped_locked"):
            result.deferred = True
            result.warnings.append("KB sync deferred because another catalog converger held the tenant lock")
    except (RuntimeError, ValueError, OSError, SQLAlchemyError, AsyncPGDataError) as e:
        result.errors.append(f"KB sync failed: {e}")
        logger.warning(f"Tenant bootstrap: KB sync failed: {e}")

    try:
        result.guardrails_synced = await _sync_guardrail_catalog(db)
    except (RuntimeError, ValueError, OSError, SQLAlchemyError, AsyncPGDataError) as e:
        result.errors.append(f"Guardrail catalog sync failed: {e}")
        logger.warning(f"Tenant bootstrap: guardrail catalog sync failed: {e}")

    try:
        result.counts_updated = await _sync_sub_agent_counts(db)
    except (RuntimeError, ValueError, OSError) as e:
        result.warnings.append(f"Sub-agent count sync failed: {e}")
        logger.warning(f"Tenant bootstrap: sub-agent count sync failed: {e}")

    try:
        result.prompt_defaults_seeded = await _sync_prompt_defaults(db)
    except (RuntimeError, ValueError, OSError, SQLAlchemyError, AsyncPGDataError) as e:
        result.errors.append(f"Prompt snapshot sync failed: {e}")
        logger.warning(f"Tenant bootstrap: prompt default sync failed: {e}")

    try:
        result.scheduled_jobs_seeded = await _seed_scheduled_jobs(db)
    except (RuntimeError, ValueError) as e:
        # Missing tenant context or other contract violations are hard failures
        # that must block bootstrap rather than degrade to a silent warning.
        result.errors.append(f"Scheduled job seed failed: {e}")
        logger.warning(f"Tenant bootstrap: scheduled job seed failed: {e}")
    except (OSError, SQLAlchemyError, AsyncPGDataError) as e:
        # Transient infra failures degrade to a warning; the next bootstrap retries.
        result.warnings.append(f"Scheduled job seed failed: {e}")
        logger.warning(f"Tenant bootstrap: scheduled job seed failed: {e}")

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

    if result.errors:
        raise TenantBootstrapError(result)

    return result
