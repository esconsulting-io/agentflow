"""Read-only agent metadata; executable graphs belong to execution loading."""

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import text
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
from framework.mcp.models import parse_mcp_tool_configuration
from framework.models.agent_models import AgentConfig
from framework.models.enums import ExecutionType
from framework.models.prompt_chips import DEFAULT_PROMPT_CHIPS, effective_prompt_chips, prompt_chip_source
from framework.observability.metrics import safe_increment
from framework.personalization import DEFAULT_STYLE, DEFAULT_VERBOSITY, DEFAULT_VOICE
from framework.security.redaction import redact_text
from framework.services.subagent_service import SubAgentService
from framework.services.tenant_config_service import get_agent_display_name_overrides
from framework.utils.db_session import session_scope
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
        # Same boundary as the execution build: validate the tenant approval
        # setting here so a malformed row fails before it reaches dispatch.
        AgentFactory.sub_agent_approval_config(config)
        implementation = SubAgent
    defaults = getattr(implementation, "_agent_config", None)
    return AgentCatalogEntry(
        config=AgentConfig.merge(defaults, config) if defaults is not None else config,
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


async def visible_parent_agent_ids(child_id: str, principal: Any) -> list[str]:
    """Project parent metadata in one read without changing relationship authority."""
    db = await get_database()
    async with db.async_session_factory() as session:
        rows = await session.execute(
            text("""
                SELECT parent.id, parent.name
                FROM agent_subagents rel
                JOIN agents parent ON parent.id = rel.parent_id AND parent.is_active = true
                WHERE rel.child_id = :child_id AND rel.is_active = true
                ORDER BY parent.id
            """),
            {"child_id": child_id},
        )
        return [id_ for id_, name in rows if agent_is_accessible(name, principal)]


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


def _skip_reason(exc: Exception) -> str:
    """Name what failed without echoing stored values: a validation message quotes its input."""
    if isinstance(exc, ValidationError):
        fields = ", ".join(
            f"{'.'.join(str(part) for part in error['loc']) or '<root>'}: {error['type']}"
            for error in exc.errors(include_url=False, include_context=False, include_input=False)
        )
        return f"{exc.error_count()} validation error(s) for {exc.title} ({fields})"
    return type(exc).__name__


async def list_agent_catalog(registry: "DatabaseBackedRegistry") -> list[tuple[AgentCatalogEntry, dict[str, Any]]]:
    """Two projected metadata reads on one short lease, then enrich."""
    await registry.ensure_tenant_ready()
    try:
        db = await get_database()
        async with db.async_session_factory() as session:
            await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            rows = (
                (
                    await session.execute(
                        text("""
                SELECT a.id, a.name, a.description, a.icon, a.is_system_agent,
                       a.llm_config, a.memory_policy, a.prompt_chips, a.enable_reflection,
                       a.retrieval_mode, a.kb_retrieval_options, a.max_turns, a.voice, a.style, a.verbosity,
                       a.max_reflection_attempts, a.reflection_model, a.image_generation_model, a.reflection_criteria,
                       a.keep_messages, a.created_by_user_id, a.sub_agent_count,
                       a.created_at, a.updated_at, a.is_active,
                       CASE WHEN json_typeof(a.additional_context) = 'object'
                            THEN '{}'::json ELSE a.additional_context END AS additional_context,
                       -- json accepts NUL and lone surrogate escapes that jsonb and the
                       -- json functions reject; hand those documents to Python whole.
                       CASE WHEN json_typeof(a.extra_metadata) = 'object'
                                 AND a.extra_metadata::text !~ '\\\\u(0000|[dD][89a-fA-F])' THEN
                           (SELECT COALESCE(json_object_agg(key, value), '{}'::json)
                            FROM json_each(a.extra_metadata)
                            WHERE key IN ('label', 'icon_color', 'require_approval'))
                           ELSE a.extra_metadata END AS metadata,
                       COALESCE(t.tool_rows, '[]'::jsonb) AS tool_rows,
                       COALESCE(k.kb_count, 0) AS kb_count,
                       COALESCE(s.skill_count, 0) AS skill_count,
                       COALESCE(c.child_names, ARRAY[]::text[]) AS child_names,
                       COALESCE(c.malformed, false) AS child_malformed
                FROM agents a
                LEFT JOIN (
                    SELECT at.agent_id, jsonb_agg(jsonb_build_object(
                               'name', t.name, 'source', t.source,
                               'assignment_valid', jsonb_typeof(at.config) = 'object',
                               'catalog_valid', t.configuration IS NULL
                                   OR jsonb_typeof(t.configuration) IN ('object', 'null'),
                               'mcp', CASE WHEN t.source = 'mcp_server' THEN t.configuration ELSE NULL END
                           ) ORDER BY t.name) AS tool_rows
                    FROM agent_tools at
                    JOIN tools t ON t.id = at.tool_id AND t.is_active = true
                    JOIN agents visible ON visible.id = at.agent_id AND visible.is_active = true
                    WHERE at.is_active = true GROUP BY at.agent_id
                ) t ON t.agent_id = a.id
                LEFT JOIN (
                    SELECT ak.agent_id, count(*) AS kb_count FROM agent_knowledge_bases ak
                    JOIN agents visible ON visible.id = ak.agent_id AND visible.is_active = true
                    WHERE ak.is_active = true GROUP BY ak.agent_id
                ) k ON k.agent_id = a.id
                LEFT JOIN (
                    SELECT sk.agent_id, count(*) AS skill_count FROM agent_skills sk
                    JOIN skills s ON s.id = sk.skill_id AND s.is_active = true AND s.enabled = true
                    JOIN agents visible ON visible.id = sk.agent_id AND visible.is_active = true
                    WHERE sk.is_active = true GROUP BY sk.agent_id
                ) s ON s.agent_id = a.id
                LEFT JOIN (
                    SELECT rel.parent_id, array_agg(child.name ORDER BY rel.child_id) AS child_names,
                           bool_or(json_typeof(child.extra_metadata) NOT IN ('object', 'null')) AS malformed
                    FROM agent_subagents rel
                    JOIN agents child ON child.id = rel.child_id AND child.is_active = true
                    JOIN agents visible ON visible.id = rel.parent_id AND visible.is_active = true
                    WHERE rel.is_active = true GROUP BY rel.parent_id
                ) c ON c.parent_id = a.id
                WHERE a.is_active = true ORDER BY a.updated_at DESC
            """)
                    )
                )
                .mappings()
                .all()
            )
            if not any(row["name"] == MAIN_AGENT_NAME for row in rows):
                raise AgentRegistryUnavailable(
                    f"Invariant violation: required system agent '{MAIN_AGENT_NAME}' is missing or inactive.",
                    operation="list_active_agents",
                )
            overrides = await get_agent_display_name_overrides(session=session)
    except AgentRegistryUnavailable:
        raise
    except DATABASE_UNAVAILABLE_ERRORS as exc:
        raise AgentRegistryUnavailable(
            "Agent registry could not list active agents.",
            operation="list_active_agents",
        ) from exc

    # Validate the same scalar/config fields as the full row mapper before per-agent
    # enrichment. A corrupt stored configuration must not silently become a default.
    configs = []
    for row in rows:
        # Same coercion as agent_model_to_config: a falsy stored value is an empty object.
        metadata = row["metadata"] or {}
        config = AgentConfig(
            id=row["id"],
            name=row["name"],
            description=row["description"],
            icon=row["icon"],
            is_system_agent=row["is_system_agent"],
            llm_config=row["llm_config"],
            memory_policy=row["memory_policy"],
            prompt_chips=row["prompt_chips"],
            enable_reflection=row["enable_reflection"],
            retrieval_mode=row["retrieval_mode"],
            kb_retrieval_options=row["kb_retrieval_options"],
            max_turns=row["max_turns"],
            voice=row["voice"] or DEFAULT_VOICE,
            style=row["style"] or DEFAULT_STYLE,
            verbosity=row["verbosity"] or DEFAULT_VERBOSITY,
            max_reflection_attempts=row["max_reflection_attempts"],
            reflection_model=row["reflection_model"],
            image_generation_model=row["image_generation_model"],
            reflection_criteria=row["reflection_criteria"],
            keep_messages=row["keep_messages"],
            created_by_user_id=row["created_by_user_id"],
            sub_agent_count=row["sub_agent_count"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            is_active=row["is_active"],
            additional_context=row["additional_context"],
            metadata=metadata,
            label=metadata.get("label") if isinstance(metadata, dict) else None,
            icon_color=metadata.get("icon_color") if isinstance(metadata, dict) else None,
        )
        configs.append(config)

    result = []
    for row, config in zip(rows, configs, strict=True):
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
            # The authority reads this projection replaces rejected a non-object
            # tools.configuration or child extra_metadata; keep leaving that agent out.
            if row["child_malformed"]:
                raise ValueError("malformed tool or sub-agent authority metadata")
            tool_names = []
            for tool in row["tool_rows"]:
                if (
                    tool["source"] == "mcp_server"
                    and parse_mcp_tool_configuration(tool["mcp"]).catalog_status != "active"
                ):
                    continue
                if not tool["assignment_valid"] or not tool["catalog_valid"]:
                    raise ValueError("malformed tool authority metadata")
                tool_names.append(tool["name"])
            children = [name for name in row["child_names"] if agent_is_accessible(name, get_auth_principal())]
            if AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED:
                child_count = 0
                for child in children:
                    if await agent_available_for_integrations(child, parent_agent_name=cfg.name):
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
                "knowledge_base_count": row["kb_count"],
                "capabilities": {"reflection": cfg.enable_reflection},
                "icon_color": cfg.icon_color,
                "llm_config": cfg.llm_config,
                "memory_policy": cfg.memory_policy.model_dump(),
                "retrieval_mode": cfg.retrieval_mode,
                "kb_retrieval_options": cfg.kb_retrieval_options.model_dump(),
                "tool_count": len(exposed_tool_names(tool_names)),
                "skill_count": row["skill_count"],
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
            if row["name"] == MAIN_AGENT_NAME:
                raise AgentRegistryUnavailable(
                    "Required main agent could not be listed.",
                    operation="list_agents",
                    agent_id=row["id"],
                    agent_name=row["name"],
                ) from exc
            # A row main's whole-row validation would have failed the request on
            # is left out instead, so say so where it can be alerted on.
            # No traceback: it ends in the exception's own message, which for a
            # validation error quotes the stored value the summary leaves out.
            logger.error(
                redact_text(f"Skipping agent '{row['id']}' in /agents listing: {_skip_reason(exc)}"),
                exc_info=False,
            )
            safe_increment("agent_catalog.listing.row_skipped", tags=[f"reason:{type(exc).__name__}"])
    return result
