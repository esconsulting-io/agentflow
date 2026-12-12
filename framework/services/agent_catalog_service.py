"""Read-only agent metadata; executable graphs belong to execution loading."""

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal, TypedDict

from pydantic import ValidationError
from sqlalchemy import RowMapping, text
from sqlalchemy.ext.asyncio import AsyncSession

from config.agent_identity import MAIN_AGENT_NAME
from config.settings import AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED
from framework.agent_request_options import validate_exact_non_empty_string
from framework.agents.access import agent_is_accessible
from framework.agents.agent import Agent
from framework.agents.agent_factory import AgentFactory
from framework.agents.registry_errors import DATABASE_UNAVAILABLE_ERRORS, AgentRegistryUnavailable
from framework.agents.sub_agent import SubAgent, sub_agent_tool_definition
from framework.context.tool_context import get_auth_principal
from framework.database.connection import get_database
from framework.domain_errors import DomainOperationError
from framework.extensions.catalog_exposure import exposed_tool_names
from framework.integrations.availability import agent_available_for_integrations
from framework.knowledge.retrieval_mode import RetrievalMode
from framework.logging.enhanced_logger import get_logger
from framework.mcp.models import parse_mcp_tool_configuration
from framework.models.agent_models import AgentConfig
from framework.models.enums import ExecutionType
from framework.models.prompt_chips import (
    DEFAULT_PROMPT_CHIPS,
    PromptChipSource,
    effective_prompt_chips,
    prompt_chip_source,
)
from framework.observability.metrics import safe_increment
from framework.personalization import DEFAULT_STYLE, DEFAULT_VERBOSITY, DEFAULT_VOICE
from framework.security.redaction import redact_text
from framework.services.tenant_config_service import get_agent_display_name_overrides
from framework.utils.db_session import session_scope
from framework.utils.display_name import resolve_agent_display_name
from framework.utils.icon_resolver import get_icon_metadata
from framework.utils.json_types import JsonObject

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
        raise DomainOperationError("access_denied", "Tenant admin permission required for this agent.")
    return entry


@asynccontextmanager
async def agent_metadata_read_session(
    db: Any, *, agent_id: str, session: AsyncSession | None = None
) -> AsyncIterator[AsyncSession]:
    """Own a short, consistent metadata read without catalog-revision admission.

    A caller's ``session`` is yielded as is: its transaction, not a fresh REPEATABLE READ one, bounds the read.
    """
    try:
        async with session_scope(db, session) as read_session:
            if session is None:
                await read_session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            yield read_session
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
        raise DomainOperationError("invalid_request", "Agent ID is required") from None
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
        raise DomainOperationError("not_found", f"Agent with ID '{validated_id}' not found")
    try:
        return _require_agent_access(agent_catalog_entry(config))
    except ValueError as exc:
        raise AgentRegistryUnavailable(
            "Agent registry could not build the requested agent.",
            operation="get_agent_by_id",
            agent_id=validated_id,
        ) from exc


def _skip_reason(exc: Exception) -> str:
    """Name what failed without echoing stored values: a validation message quotes its input."""
    if isinstance(exc, ValidationError):
        fields = ", ".join(
            f"{'.'.join(str(part) for part in error['loc']) or '<root>'}: {error['type']}"
            for error in exc.errors(include_url=False, include_context=False, include_input=False)
        )
        return f"{exc.error_count()} validation error(s) for {exc.title} ({fields})"
    return type(exc).__name__


# Each assignment aggregate is a MATERIALIZED CTE so it runs once for the whole catalog. Inlined, the planner can
# rescan it once per agent when it underestimates live agents (archived_at has no statistics until agents is analyzed,
# and small tenant tables may never reach the autovacuum threshold). The CTEs sit in a subquery so the statement stays
# a plain SELECT.
_AGENT_CATALOG_SQL = """
                SELECT catalog.* FROM (
                WITH
                tool_agg AS MATERIALIZED (
                        SELECT at.agent_id, jsonb_agg(jsonb_build_object(
                                   'name', t.name, 'source', t.source,
                                   'assignment_valid', jsonb_typeof(at.config) = 'object',
                                   'catalog_valid', t.configuration IS NULL
                                       OR jsonb_typeof(t.configuration) IN ('object', 'null'),
                                   'mcp', CASE WHEN t.source = 'mcp_server' THEN t.configuration ELSE NULL END
                               ) ORDER BY t.name) AS tool_rows
                        FROM agent_tools at
                        JOIN tools t ON t.id = at.tool_id AND (t.available = true AND t.archived_at IS NULL)
                        JOIN agents visible ON visible.id = at.agent_id AND visible.archived_at IS NULL
                        WHERE at.archived_at IS NULL GROUP BY at.agent_id
                ),
                kb_agg AS MATERIALIZED (
                        SELECT ak.agent_id, count(*) AS kb_count FROM agent_knowledge_bases ak
                        JOIN agents visible ON visible.id = ak.agent_id AND visible.archived_at IS NULL
                        WHERE ak.archived_at IS NULL GROUP BY ak.agent_id
                ),
                skill_agg AS MATERIALIZED (
                        SELECT sk.agent_id, count(*) AS skill_count FROM agent_skills sk
                        JOIN skills s ON s.id = sk.skill_id AND s.archived_at IS NULL AND s.available = true
                        JOIN agents visible ON visible.id = sk.agent_id AND visible.archived_at IS NULL
                        WHERE sk.archived_at IS NULL GROUP BY sk.agent_id
                ),
                child_agg AS MATERIALIZED (
                        SELECT rel.parent_id, array_agg(child.name ORDER BY rel.child_id) AS child_names
                        FROM agent_subagents rel
                        JOIN agents child ON child.id = rel.child_id AND child.archived_at IS NULL
                        JOIN agents visible ON visible.id = rel.parent_id AND visible.archived_at IS NULL
                        WHERE rel.archived_at IS NULL GROUP BY rel.parent_id
                ),
                parent_agg AS MATERIALIZED (
                        SELECT rel.child_id, array_agg(rel.parent_id ORDER BY rel.parent_id) AS parent_ids
                        FROM agent_subagents rel
                        JOIN agents parent ON parent.id = rel.parent_id AND parent.archived_at IS NULL
                        WHERE rel.archived_at IS NULL GROUP BY rel.child_id
                )
                SELECT a.id, a.revision, a.name, a.description, a.icon, a.is_system_agent,
                       a.llm_config, a.memory_policy, a.prompt_chips,
                       a.retrieval_mode, a.kb_retrieval_options, a.max_turns, a.voice, a.style, a.verbosity,
                       a.keep_messages, a.created_by_user_id, a.sub_agent_count,
                       a.created_at, a.updated_at, a.archived_at IS NULL AS is_active, a.available,
                       CASE WHEN a.id = :detail_agent_id THEN a.additional_context
                            WHEN jsonb_typeof(a.additional_context) = 'object'
                            THEN '{}'::jsonb ELSE a.additional_context END AS additional_context,
                       CASE WHEN jsonb_typeof(a.extra_metadata) = 'object' THEN
                           (SELECT COALESCE(jsonb_object_agg(key, value), '{}'::jsonb)
                            FROM jsonb_each(a.extra_metadata)
                            WHERE key IN ('label', 'icon_color', 'require_approval')
                               OR (a.id = :detail_agent_id AND key = 'animation_type'))
                           ELSE a.extra_metadata END AS metadata,
                       COALESCE(tool_agg.tool_rows, '[]'::jsonb) AS tool_rows,
                       COALESCE(kb_agg.kb_count, 0) AS kb_count,
                       COALESCE(skill_agg.skill_count, 0) AS skill_count,
                       COALESCE(child_agg.child_names, ARRAY[]::text[]) AS child_names,
                       COALESCE(parent_agg.parent_ids, ARRAY[]::text[]) AS parent_ids
                FROM agents a
                LEFT JOIN tool_agg ON tool_agg.agent_id = a.id
                LEFT JOIN kb_agg ON kb_agg.agent_id = a.id
                LEFT JOIN skill_agg ON skill_agg.agent_id = a.id
                LEFT JOIN child_agg ON child_agg.parent_id = a.id
                LEFT JOIN parent_agg ON parent_agg.child_id = a.id
                WHERE a.archived_at IS NULL
                ) catalog ORDER BY catalog.updated_at DESC, catalog.id DESC
            """


async def _read_catalog_rows(
    detail_agent_id: str | None, *, session: AsyncSession | None = None
) -> tuple[Sequence[RowMapping], dict[str, str]]:
    """Run the projected catalog read and the display-name overrides read on one short lease.

    A caller's ``session`` is joined as is: its transaction, not a fresh REPEATABLE READ one, bounds both reads.
    """
    try:
        db = await get_database()
        async with session_scope(db, session) as read_session:
            if session is None:
                await read_session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            rows = (
                (await read_session.execute(text(_AGENT_CATALOG_SQL), {"detail_agent_id": detail_agent_id}))
                .mappings()
                .all()
            )
            if not any(row["name"] == MAIN_AGENT_NAME for row in rows):
                raise AgentRegistryUnavailable(
                    f"Invariant violation: required system agent '{MAIN_AGENT_NAME}' is missing or inactive.",
                    operation="list_active_agents",
                )
            overrides = await get_agent_display_name_overrides(session=read_session)
    except AgentRegistryUnavailable:
        raise
    except DATABASE_UNAVAILABLE_ERRORS as exc:
        raise AgentRegistryUnavailable(
            "Agent registry could not list active agents.",
            operation="list_active_agents",
        ) from exc
    return rows, overrides


def _catalog_row_config(row: Any) -> AgentConfig:
    """Validate a projected row with the same scalar/config fields as the full row mapper."""
    # Same coercion as agent_model_to_config: a falsy stored value is an empty object.
    metadata = row["metadata"] or {}
    return AgentConfig(
        revision=row["revision"],
        id=row["id"],
        name=row["name"],
        description=row["description"],
        icon=row["icon"],
        is_system_agent=row["is_system_agent"],
        llm_config=row["llm_config"],
        memory_policy=row["memory_policy"],
        prompt_chips=row["prompt_chips"],
        retrieval_mode=row["retrieval_mode"],
        kb_retrieval_options=row["kb_retrieval_options"],
        max_turns=row["max_turns"],
        voice=row["voice"] or DEFAULT_VOICE,
        style=row["style"] or DEFAULT_STYLE,
        verbosity=row["verbosity"] or DEFAULT_VERBOSITY,
        keep_messages=row["keep_messages"],
        created_by_user_id=row["created_by_user_id"],
        sub_agent_count=row["sub_agent_count"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        is_active=row["is_active"],
        available=row["available"],
        additional_context=row["additional_context"],
        metadata=metadata,
        label=metadata.get("label") if isinstance(metadata, dict) else None,
        icon_color=metadata.get("icon_color") if isinstance(metadata, dict) else None,
    )


def _catalog_row_tool_names(row: Any) -> list[str]:
    """Active tool names of a row; raise on authority metadata the full reads would reject."""
    # The authority reads this projection replaces rejected a non-object
    # tools.configuration; keep leaving that agent out. A child's extra_metadata
    # is an object or NULL by CHECK (ck_agents_extra_metadata_jsonb_type).
    tool_names = []
    for tool in row["tool_rows"]:
        if tool["source"] == "mcp_server" and parse_mcp_tool_configuration(tool["mcp"]).catalog_status != "active":
            continue
        if not tool["assignment_valid"] or not tool["catalog_valid"]:
            raise ValueError("malformed tool authority metadata")
        tool_names.append(tool["name"])
    return tool_names


async def _catalog_child_count(row: Any, parent_agent_name: str) -> int:
    children = [name for name in row["child_names"] if agent_is_accessible(name, get_auth_principal())]
    if not AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED:
        return len(children)
    child_count = 0
    for child in children:
        if await agent_available_for_integrations(child, parent_agent_name=parent_agent_name):
            child_count += 1
    return child_count


class AgentCatalogPayload(TypedDict):
    """One listed agent's summary values, as the /agents endpoints project them into ``AgentSummary``."""

    id: str
    name: str
    label: str | None
    display_name: str
    default_display_name: str
    display_name_override: str | None
    description: str
    source: Literal["system", "custom"]
    available: bool
    created_by_user_id: str | None
    created_at: datetime | None
    updated_at: datetime | None
    icon: str | None
    icon_url: str | None
    icon_display: str | None
    icon_color: str | None
    role: str
    can_be_chat_root: bool
    performance_stats: JsonObject
    sub_agent_count: int
    parent_ids: list[str]
    knowledge_base_count: int
    tool_count: int
    skill_count: int
    llm_config: JsonObject
    memory_policy: JsonObject
    retrieval_mode: RetrievalMode
    kb_retrieval_options: JsonObject
    prompt_chips: list[JsonObject]
    prompt_chips_source: PromptChipSource
    default_prompt_chips: list[JsonObject]
    tool_definition: JsonObject | None


def _catalog_payload(
    registry: "DatabaseBackedRegistry",
    row: Any,
    entry: AgentCatalogEntry,
    *,
    overrides: dict[str, str],
    tool_names: list[str],
    child_count: int,
) -> AgentCatalogPayload:
    cfg = entry.config
    assert cfg.id is not None
    icon = get_icon_metadata(cfg.icon or getattr(entry.implementation, "_default_icon", None))
    cached = registry.cached_performance_stats(cfg.id)
    return {
        "id": cfg.id,
        "name": cfg.name,
        "label": cfg.label,
        "display_name": resolve_agent_display_name(
            name=cfg.name, decorator_label=cfg.label, tenant_override=overrides.get(cfg.name)
        ),
        "default_display_name": resolve_agent_display_name(
            name=cfg.name, decorator_label=cfg.label, tenant_override=None
        ),
        "display_name_override": overrides.get(cfg.name),
        "description": cfg.description or f"Executable: {cfg.name}",
        "source": "system" if cfg.is_system_agent else "custom",
        "available": cfg.available,
        "created_by_user_id": cfg.created_by_user_id,
        "created_at": cfg.created_at,
        "updated_at": cfg.updated_at,
        "icon": icon.get("icon"),
        "icon_url": icon.get("url"),
        "icon_display": icon.get("display"),
        "icon_color": cfg.icon_color,
        "role": entry.role.value,
        "can_be_chat_root": not AgentFactory.inherits_parent_tools(cfg.name),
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
        "parent_ids": list(row["parent_ids"]),
        "knowledge_base_count": row["kb_count"],
        "tool_count": len(exposed_tool_names(tool_names)),
        "skill_count": row["skill_count"],
        "llm_config": cfg.llm_config,
        "memory_policy": cfg.memory_policy.model_dump(),
        "retrieval_mode": cfg.retrieval_mode,
        "kb_retrieval_options": cfg.kb_retrieval_options.model_dump(),
        "prompt_chips": [chip.model_dump() for chip in effective_prompt_chips(cfg.prompt_chips)],
        "prompt_chips_source": prompt_chip_source(cfg.prompt_chips),
        "default_prompt_chips": [chip.model_dump() for chip in DEFAULT_PROMPT_CHIPS],
        "tool_definition": sub_agent_tool_definition(entry.implementation, name=cfg.name, description=cfg.description)
        if issubclass(entry.implementation, SubAgent)
        else None,
    }


async def _catalog_row_entry(
    registry: "DatabaseBackedRegistry", row: Any, config: AgentConfig, overrides: dict[str, str]
) -> tuple[AgentCatalogEntry, AgentCatalogPayload] | None:
    """Enrich one validated row; None for a system sub-agent with no parents."""
    entry = agent_catalog_entry(config)
    if (
        config.is_system_agent
        and issubclass(entry.implementation, SubAgent)
        and not entry.implementation._sub_agent_definition.parents
    ):
        return None
    cfg = entry.config
    assert cfg.id is not None
    tool_names = _catalog_row_tool_names(row)
    child_count = await _catalog_child_count(row, cfg.name)
    payload = _catalog_payload(
        registry, row, entry, overrides=overrides, tool_names=tool_names, child_count=child_count
    )
    return entry, payload


def _record_skipped_catalog_row(row: Any, exc: Exception) -> None:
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
        event="agent_catalog.row_skipped",
    )
    safe_increment("agent_catalog.listing.row_skipped", tags=[f"reason:{type(exc).__name__}"])


async def list_agent_catalog(
    registry: "DatabaseBackedRegistry",
    *,
    detail_agent_id: str | None = None,
    session: AsyncSession | None = None,
) -> list[tuple[AgentCatalogEntry, AgentCatalogPayload]]:
    """Two projected metadata reads on one short lease (or the caller's ``session``), then enrich.

    Each payload carries ``parent_ids``: the active parents the agent is assigned to as a sub-agent.
    """
    await registry.ensure_tenant_ready()
    rows, overrides = await _read_catalog_rows(detail_agent_id, session=session)

    # Validate the same scalar/config fields as the full row mapper before per-agent
    # enrichment. A corrupt stored configuration must not silently become a default.
    configs = [_catalog_row_config(row) for row in rows]

    result = []
    for row, config in zip(rows, configs, strict=True):
        try:
            listed = await _catalog_row_entry(registry, row, config, overrides)
        # allow[ERR-5/broad-catch-no-traceback:sensitive-message]: the skip log records the error type only
        except Exception as exc:  # noqa: BLE001 — one broken agent shouldn't 500 the whole listing
            _record_skipped_catalog_row(row, exc)
            continue
        if listed is not None:
            result.append(listed)
    return result
