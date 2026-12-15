"""Read-only agent metadata; executable graphs belong to execution loading."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, Protocol, TypedDict

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from config.agent_identity import MAIN_AGENT_NAME
from config.settings import AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED
from framework.agent_catalog.access import agent_is_accessible
from framework.agent_registry_errors import DATABASE_UNAVAILABLE_ERRORS, AgentRegistryUnavailable
from framework.agent_request_options import validate_exact_non_empty_string
from framework.agents.agent import Agent
from framework.agents.agent_factory import AgentFactory
from framework.agents.sub_agent import SubAgent, sub_agent_tool_definition
from framework.catalog.agent_catalog_service import read_catalog_rows
from framework.catalog.agent_definition_store import AgentDefinitionStore
from framework.catalog_exposure import exposed_tool_names
from framework.context.tool_context import get_auth_principal
from framework.database.connection import get_database
from framework.domain_errors import DomainOperationError
from framework.execution_contract import ExecutionType
from framework.integrations.availability import agent_available_for_integrations
from framework.mcp_contract import parse_mcp_tool_configuration
from framework.models.agent_models import AgentConfig
from framework.models.prompt_chips import (
    DEFAULT_PROMPT_CHIPS,
    PromptChipSource,
    effective_prompt_chips,
    prompt_chip_source,
)
from framework.observability.enhanced_logger import get_logger
from framework.observability.metrics import safe_increment
from framework.personalization import DEFAULT_STYLE, DEFAULT_VERBOSITY, DEFAULT_VOICE
from framework.security.redaction import redact_text
from framework.utils.display_name import resolve_agent_display_name
from framework.utils.icon_resolver import get_icon_metadata
from framework.utils.json_types import JsonObject
from framework.utils.retrieval_mode import RetrievalMode

logger = get_logger()


class _CatalogRegistry(Protocol):
    async def ensure_tenant_ready(self) -> None: ...

    def cached_performance_stats(self, agent_id: str) -> dict[str, Any] | None: ...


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


class CatalogRowRejected(ValueError):
    """A stored agent row this process cannot list, with a stable code that names the cause without stored values."""

    reason_code: str = "rejected"


class SystemAgentNotInRelease(CatalogRowRejected):
    """A system agent row whose implementation this process's release does not register.

    During a rolling deploy an older task reads rows a newer release seeded (and the
    reverse on a step-back), so this is release skew, not a corrupt row. A system
    agent removed from code is retired by a migration, which ends the skew for good.
    """

    reason_code = "system_agent_not_in_release"


class InvalidSubAgentApprovalSetting(CatalogRowRejected):
    reason_code = "invalid_sub_agent_approval_setting"


class MalformedToolAuthorityMetadata(CatalogRowRejected):
    reason_code = "malformed_tool_authority_metadata"


def agent_catalog_entry(config: AgentConfig) -> AgentCatalogEntry:
    if config.is_system_agent:
        AgentFactory.ensure_implementations_registered()
        implementation = AgentFactory._implementations.get(config.name)
        if implementation is None:
            raise SystemAgentNotInRelease(
                f"Invariant violation: missing implementation for system agent '{config.name}'"
            )
    else:
        # Same boundary as the execution build: validate the tenant approval
        # setting here so a malformed row fails before it reaches dispatch.
        try:
            AgentFactory.sub_agent_approval_config(config)
        except ValueError as exc:
            raise InvalidSubAgentApprovalSetting(str(exc)) from exc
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
            config = await AgentDefinitionStore(db).get_agent(validated_id, session=session)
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


def _skip_reason_code(exc: Exception) -> str:
    """A stable, value-free code for the metric tag and the log's ``data``."""
    if isinstance(exc, CatalogRowRejected):
        return exc.reason_code
    if isinstance(exc, ValidationError):
        return "invalid_stored_configuration"
    return type(exc).__name__


def _skip_reason(exc: Exception) -> str:
    """Name what failed without echoing stored values: a validation message quotes its input."""
    if isinstance(exc, ValidationError):
        fields = ", ".join(
            f"{'.'.join(str(part) for part in error['loc']) or '<root>'}: {error['type']}"
            for error in exc.errors(include_url=False, include_context=False, include_input=False)
        )
        return f"{exc.error_count()} validation error(s) for {exc.title} ({fields})"
    return _skip_reason_code(exc)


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
            raise MalformedToolAuthorityMetadata("malformed tool authority metadata")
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
    registry: _CatalogRegistry,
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
    registry: _CatalogRegistry, row: Any, config: AgentConfig, overrides: dict[str, str]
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
    reason_code = _skip_reason_code(exc)
    data = {"agent_id": row["id"], "agent_name": row["name"], "reason": reason_code}
    safe_increment("agent_catalog.listing.row_skipped", tags=[f"reason:{reason_code}"])
    if isinstance(exc, SystemAgentNotInRelease):
        # Release skew while tasks of two releases share a tenant: expected, and
        # it ends with the rollout. An error here would page on every deploy.
        logger.warning(
            redact_text(
                f"Skipping system agent '{row['name']}' ({row['id']}) in /agents listing: "
                "this release does not register its implementation"
            ),
            event="agent_catalog.system_agent_not_in_release",
            data=data,
        )
        return
    # A row main's whole-row validation would have failed the request on
    # is left out instead, so say so where it can be alerted on.
    # No traceback: it ends in the exception's own message, which for a
    # validation error quotes the stored value the summary leaves out.
    logger.error(
        redact_text(f"Skipping agent '{row['id']}' ('{row['name']}') in /agents listing: {_skip_reason(exc)}"),
        exc_info=False,
        event="agent_catalog.row_skipped",
        data=data,
    )


async def list_agent_catalog(
    registry: _CatalogRegistry,
    *,
    detail_agent_id: str | None = None,
    session: AsyncSession | None = None,
) -> list[tuple[AgentCatalogEntry, AgentCatalogPayload]]:
    """Two projected metadata reads on one short lease (or the caller's ``session``), then enrich.

    Each payload carries ``parent_ids``: the active parents the agent is assigned to as a sub-agent.
    """
    await registry.ensure_tenant_ready()
    rows, overrides = await read_catalog_rows(detail_agent_id, session=session)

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
