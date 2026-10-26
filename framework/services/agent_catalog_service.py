"""Read-only agent metadata; executable graphs belong to execution loading."""

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from config.settings import AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED, MAIN_AGENT_NAME
from framework.agent_request_options import validate_exact_non_empty_string
from framework.agents.access import agent_is_accessible
from framework.agents.agent import Agent
from framework.agents.agent_factory import AgentFactory
from framework.agents.display_name import resolve_agent_display_name
from framework.agents.identity import is_main_agent
from framework.agents.registry_errors import DATABASE_UNAVAILABLE_ERRORS, AgentRegistryUnavailable
from framework.agents.sub_agent import SubAgent, sub_agent_tool_definition
from framework.context.tool_context import get_auth_principal
from framework.database.connection import get_database
from framework.extensions.catalog_exposure import exposed_tool_names
from framework.integrations.availability import agent_available_for_integrations
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import AgentConfig
from framework.models.enums import ExecutionType
from framework.models.prompt_chips import DEFAULT_PROMPT_CHIPS, effective_prompt_chips, prompt_chip_source
from framework.services.agent_relationship_authority_service import get_active_sub_agent_relationships
from framework.services.agent_tool_assignment_service import get_active_agent_tool_assignments, session_scope
from framework.services.subagent_service import SubAgentService
from framework.services.tenant_config_service import get_agent_display_name_overrides
from framework.skills import count_skills_by_agent_ids
from framework.utils.icon_resolver import get_icon_metadata

logger = get_logger()

if TYPE_CHECKING:
    from framework.agents.database_registry import DatabaseBackedRegistry


@dataclass(frozen=True)
class AgentCatalogEntry:
    config: AgentConfig
    implementation: type[Agent]

    @property
    def name(self) -> str:
        return self.config.name

    @property
    def description(self) -> str:
        return self.config.description or getattr(self.implementation, "description", f"Executable: {self.name}")

    @property
    def label(self) -> str | None:
        return self.config.label or getattr(self.implementation, "label", None)

    @property
    def icon(self) -> str | None:
        return self.config.icon or getattr(self.implementation, "_default_icon", None)

    @property
    def icon_type(self) -> str:
        return getattr(self.implementation, "icon_type", "heroicon")

    @property
    def _db_agent_id(self) -> str | None:
        return self.config.id

    @property
    def role(self) -> ExecutionType:
        return ExecutionType.SUB_AGENT if issubclass(self.implementation, SubAgent) else ExecutionType.AGENT

    @property
    def integration_dependencies(self):
        return getattr(self.implementation, "integration_dependencies", ())


def agent_catalog_entry(config: AgentConfig) -> AgentCatalogEntry:
    if config.is_system_agent:
        AgentFactory.ensure_implementations_registered()
        implementation = AgentFactory._implementations.get(config.name)
        if implementation is None:
            raise ValueError(f"Invariant violation: missing implementation for system agent '{config.name}'")
    else:
        # Same boundary as the execution build: only user-created agents take
        # their approval policy from metadata, so only they are validated here.
        AgentFactory.metadata_requires_approval(config)
        implementation = SubAgent
    return AgentCatalogEntry(
        config=AgentConfig.merge(getattr(implementation, "_agent_config", None), config),
        implementation=implementation,
    )


def _require_agent_access(entry: AgentCatalogEntry) -> AgentCatalogEntry:
    """Keep API admission independent of executable construction."""
    if not agent_is_accessible(entry.name, get_auth_principal()):
        raise HTTPException(status_code=403, detail="Tenant admin permission required for this agent.")
    return entry


@asynccontextmanager
async def agent_metadata_read_session(db: Any, *, agent_id: str) -> AsyncIterator[AsyncSession]:
    """Own a short, consistent metadata read without catalog-revision admission."""
    try:
        async with db.async_session_factory() as session:
            await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            yield session
    except DATABASE_UNAVAILABLE_ERRORS as exc:
        raise AgentRegistryUnavailable(
            "Agent registry could not load the requested agent.",
            operation="get_agent_by_id",
            agent_id=agent_id,
        ) from exc


async def get_active_agent_catalog_entry(agent_id: str, *, session: AsyncSession | None = None) -> AgentCatalogEntry:
    """Validate an active metadata identity without bootstrap or runtime hydration."""
    try:
        validated_id = validate_exact_non_empty_string(agent_id, "agent_id", required=True)
    except ValueError:
        raise HTTPException(status_code=400, detail="Agent ID is required") from None
    assert validated_id is not None
    try:
        db = await get_database()
        try:
            config = await db.get_agent(validated_id, session=session)
        except ValueError as exc:
            raise AgentRegistryUnavailable(
                "Agent registry could not build the requested agent.",
                operation="get_agent_by_id",
                agent_id=validated_id,
            ) from exc
    except AgentRegistryUnavailable:
        raise
    except DATABASE_UNAVAILABLE_ERRORS as exc:
        raise AgentRegistryUnavailable(
            "Agent registry could not load the requested agent.",
            operation="get_agent_by_id",
            agent_id=validated_id,
        ) from exc
    if config is None or not config.is_active:
        raise HTTPException(status_code=404, detail=f"Agent with ID '{validated_id}' not found")
    try:
        return _require_agent_access(agent_catalog_entry(config))
    except ValueError as exc:
        raise AgentRegistryUnavailable(
            "Agent registry could not build the requested agent.",
            operation="get_agent_by_id",
            agent_id=validated_id,
        ) from exc


async def get_active_sub_agent_catalog_entry(
    parent_id: str, child_id: str, *, session: AsyncSession | None = None
) -> AgentCatalogEntry:
    """Admin metadata target: active assigned child (by id or name), or a parentless non-main agent."""
    try:
        validated_child_id = validate_exact_non_empty_string(child_id, "subagent_id", required=True)
    except ValueError:
        raise HTTPException(status_code=400, detail="Sub-agent ID is required") from None
    assert validated_child_id is not None
    not_found = HTTPException(status_code=404, detail=f"Sub-agent '{validated_child_id}' not found")
    try:
        db = await get_database()
        async with session_scope(db, session) as scoped:
            parent = await get_active_agent_catalog_entry(parent_id, session=scoped)
            assert parent.config.id is not None
            child = await db.get_agent(validated_child_id, session=scoped)
            if child is None:
                # The runtime lookup these routes used also resolved an assigned child by its
                # registered name. Only an id miss pays this read; an assigned child needs no
                # further ownership check.
                child = await db.get_active_child_agent_by_name(parent.config.id, validated_child_id, session=scoped)
                if child is None:
                    raise not_found
            else:
                if not child.is_active:
                    raise not_found
                parents = await SubAgentService.list_active_parent_ids_by_child([validated_child_id], session=scoped)
                child_parents = parents.get(validated_child_id, [])
                if parent.config.id not in child_parents and (is_main_agent(child) or child_parents):
                    raise not_found
        return _require_agent_access(agent_catalog_entry(child))
    except AgentRegistryUnavailable:
        raise
    except (*DATABASE_UNAVAILABLE_ERRORS, ValueError) as exc:
        # Same contract as the runtime lookup: an unreadable or invalid child is 503, not 500.
        raise AgentRegistryUnavailable(
            "Agent registry could not load the requested sub-agent.",
            operation="get_sub_agent_by_id",
            agent_id=validated_child_id,
        ) from exc


async def get_active_agent_config(agent_id: str, *, session: AsyncSession | None = None) -> AgentConfig:
    return (await get_active_agent_catalog_entry(agent_id, session=session)).config


@contextmanager
def registry_error_contract(agent_id: str) -> Iterator[None]:
    """Report failures of a metadata read as the registry lookup it replaced did (503)."""
    try:
        yield
    except AgentRegistryUnavailable:
        raise
    except ValueError as exc:
        raise AgentRegistryUnavailable(
            "Agent registry could not build the requested agent.",
            operation="get_agent_by_id",
            agent_id=agent_id,
        ) from exc
    except DATABASE_UNAVAILABLE_ERRORS as exc:
        raise AgentRegistryUnavailable(
            "Agent registry could not load the requested agent.",
            operation="get_agent_by_id",
            agent_id=agent_id,
        ) from exc


@asynccontextmanager
async def agent_metadata_lease(db: Any, agent_id: str) -> AsyncIterator[AsyncSession]:
    """Hold one metadata lease and report its failures as the registry lookup did.

    The reads that follow the identity lookup on the same lease (assignments,
    relationships, overrides) used to run inside the registry build, which
    reported database and invariant failures as a retryable 503.
    """
    with registry_error_contract(agent_id):
        async with agent_metadata_read_session(db, agent_id=agent_id) as session:
            yield session


async def _authority_by_agent(read: Any, db: Any, agent_ids: list[str], session: AsyncSession) -> dict[str, Any]:
    """Read one authority set for every agent; isolate malformed rows per agent.

    The set-wise read raises ValueError for the whole batch when one row is
    malformed. Only then re-read per agent on the same lease and leave the
    offending agents out, so the projection skips them instead of failing.
    """
    try:
        return await read(db, agent_ids, session=session)
    except ValueError:
        logger.warning(
            "Falling back to per-agent authority validation because the batch snapshot contains malformed metadata"
        )
    by_agent: dict[str, Any] = {}
    for agent_id in agent_ids:
        try:
            by_agent.update(await read(db, [agent_id], session=session))
        except ValueError as exc:
            logger.warning(f"Agent '{agent_id}' has malformed authority metadata: {exc}")
    return by_agent


async def list_agent_catalog(registry: "DatabaseBackedRegistry") -> list[tuple[AgentCatalogEntry, dict[str, Any]]]:
    """Six set-wise reads on one short lease, then pure metadata projection."""
    # Before the lease: first-request bootstrap must never nest inside it.
    await registry.ensure_tenant_ready()
    try:
        db = await get_database()
        async with db.async_session_factory() as session:
            configs = await db.list_agents(limit=None, active_only=True, session=session)
            if not any(config.name == MAIN_AGENT_NAME for config in configs):
                raise AgentRegistryUnavailable(
                    f"Invariant violation: required system agent '{MAIN_AGENT_NAME}' is missing or inactive.",
                    operation="list_active_agents",
                )
            agent_ids: list[str] = []
            for config in configs:
                if config.id is None:
                    raise ValueError("Persisted agent configuration must have an ID")
                agent_ids.append(config.id)
            assignments = await _authority_by_agent(get_active_agent_tool_assignments, db, agent_ids, session)
            relationships = await _authority_by_agent(get_active_sub_agent_relationships, db, agent_ids, session)
            kb_ids = await db.get_knowledge_bases_by_agent_ids(agent_ids, session=session)
            skill_counts = await count_skills_by_agent_ids(db, agent_ids, session=session)
            overrides = await get_agent_display_name_overrides(session=session)
    except AgentRegistryUnavailable:
        raise
    except DATABASE_UNAVAILABLE_ERRORS as exc:
        raise AgentRegistryUnavailable(
            "Agent registry could not list active agents.",
            operation="list_active_agents",
        ) from exc

    result = []
    for config in configs:
        try:
            entry = agent_catalog_entry(config)
            if (
                config.is_system_agent
                and entry.role == ExecutionType.SUB_AGENT
                and not getattr(entry.implementation, "_parent_agent_names", [])
            ):
                continue
            cfg = entry.config
            assert cfg.id is not None
            children = relationships[cfg.id]
            if AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED:
                child_count = 0
                for child in children:
                    if await agent_available_for_integrations(child.child_name, parent_agent_name=cfg.name):
                        child_count += 1
            else:
                child_count = len(children)
            icon = get_icon_metadata(
                icon=cfg.icon or getattr(entry.implementation, "_default_icon", None),
                icon_type=getattr(entry.implementation, "icon_type", "heroicon"),
            )
            cached = registry.cached_performance_stats(cfg.id)
            payload = {
                "id": cfg.id,
                "name": cfg.name,
                "display_name": resolve_agent_display_name(
                    name=cfg.name, decorator_label=cfg.label, tenant_override=overrides.get(cfg.name)
                ),
                "description": cfg.description or f"Executable: {cfg.name}",
                "icon": icon.get("icon"),
                "icon_type": icon.get("type"),
                "icon_url": icon.get("url"),
                "icon_display": icon.get("display"),
                "role": entry.role.value,
                "performance_stats": cached
                or {
                    "name": cfg.name,
                    "total_requests": 0,
                    "success_count": 0,
                    "error_count": 0,
                    "success_rate": 0.0,
                    "total_duration": 0.0,
                    "avg_duration": 0.0,
                },
                "sub_agent_count": child_count,
                "knowledge_base_count": len(kb_ids[cfg.id]),
                "capabilities": {"reflection": cfg.enable_reflection},
                "icon_color": cfg.icon_color,
                "llm_config": cfg.llm_config,
                "memory_policy": cfg.memory_policy.model_dump(),
                "retrieval_mode": cfg.retrieval_mode,
                "tool_count": len(exposed_tool_names(assignments[cfg.id].tool_names)),
                "skill_count": skill_counts[cfg.id],
                "can_be_chat_root": not AgentFactory.inherits_parent_tools(cfg.name),
                "status": "active",
                "prompt_chips": [chip.model_dump() for chip in effective_prompt_chips(cfg.prompt_chips)],
                "prompt_chips_source": prompt_chip_source(cfg.prompt_chips),
                "default_prompt_chips": [chip.model_dump() for chip in DEFAULT_PROMPT_CHIPS],
            }
            if entry.role == ExecutionType.SUB_AGENT:
                # SubAgent.to_dict() keys; a registry-loaded agent has no parent.
                payload["parent_agent_id"] = None
                payload["tool_definition"] = sub_agent_tool_definition(
                    entry.implementation, name=cfg.name, description=cfg.description
                )
                payload["sub_agent_type"] = "sub_agent"
            result.append((entry, payload))
        except Exception as exc:  # noqa: BLE001 — one broken agent shouldn't 500 the whole listing
            if config.name == MAIN_AGENT_NAME:
                raise AgentRegistryUnavailable(
                    "Required main agent could not be listed.",
                    operation="list_agents",
                    agent_id=config.id,
                    agent_name=config.name,
                ) from exc
            logger.warning(f"Skipping agent '{config.id}' in /agents listing: {exc}")
    return result
