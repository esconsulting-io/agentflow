"""Canonical reads for active direct tool assignments."""

from collections.abc import Collection, Mapping
from dataclasses import dataclass
import hashlib
import json
from typing import TYPE_CHECKING, Any

from agentflow_core.config.settings import MCP_TOOL_PROJECTION_MAX_STALE_SECONDS
from agentflow_core.database.mcp_assignment import _EFFECTIVE_SERVER_ASSIGNMENT

if TYPE_CHECKING:
    from agentflow_core.execution.runtime_context import ToolRuntimeContext

from sqlalchemy import text

from agentflow_core.catalog.tool_reads import ToolCatalogReader
from agentflow_core.database.mcp_tool_access import TOOL_ACCESS_IS_CURRENT, UNSETTLED_TOOL_ACCESS_SECONDS
from agentflow_core.database.proposed_assignments import assignment_text
from agentflow_core.mcp_contract import parse_mcp_tool_configuration
from agentflow_core.models.tool_data import ToolData
from agentflow_core.plugins.contributed_resources import contributed_resources
from agentflow_core.tool_catalog import MCP_SERVER_TOOL_SOURCE, RUN_RESOURCE_TOOL_LABELS
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.utils.db_session import session_scope


class AgentToolAuthorityError(RuntimeError):
    """Raised when a tool is inactive or its execution policy changed since runtime construction."""

    def __init__(self, tool_names: Collection[str]):
        self.tool_names = tuple(sorted(tool_names))
        super().__init__(
            f"Tools are no longer available with the expected policy for this agent: {', '.join(self.tool_names)}"
        )


@dataclass(frozen=True)
class ActiveAgentToolAssignments:
    """Active direct tool assignments for one active agent."""

    agent_id: str
    agent_name: str
    tool_ids: tuple[str, ...] = ()
    tool_fingerprints: tuple[tuple[str, str], ...] = ()
    agent_updated_at: str | None = None

    @property
    def tool_names(self) -> tuple[str, ...]:
        return tuple(name for name, _fingerprint in self.tool_fingerprints)

    @property
    def tool_count(self) -> int:
        return len(self.tool_fingerprints)


def _tool_authority_fingerprint(row: Any) -> str:
    assignment_config = row.assignment_config
    catalog_config = {} if row.catalog_config is None else row.catalog_config
    if not isinstance(assignment_config, dict):
        raise ValueError(f"agent_tools.config for tool '{row.tool_name}' must be an object")
    if not isinstance(catalog_config, dict):
        raise ValueError(f"tools.configuration for tool '{row.tool_name}' must be an object or null")
    payload = json.dumps(
        {
            "assignment_config": assignment_config,
            # Display labels and the general modification timestamp are not execution policy.
            # Keep every other configuration key, including unknown extension-owned policy.
            "catalog_config": {key: value for key, value in catalog_config.items() if key != "display_name"},
            "tool_contract": row.tool_contract,
        },
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def active_tool_authority(assignments: ActiveAgentToolAssignments) -> tuple[frozenset[str], dict[str, str]]:
    """Project one assignment snapshot to tool names and policy fingerprints."""
    return frozenset(assignments.tool_names), dict(assignments.tool_fingerprints)


async def get_active_agent_tool_assignments(
    db: Any,
    agent_ids: Collection[str] | None = None,
    *,
    session: Any | None = None,
    mcp_runtime: "ToolRuntimeContext | None" = None,
) -> dict[str, ActiveAgentToolAssignments]:
    """Return active direct tool assignments keyed by active agent ID.

    ``None`` loads every active agent for tenant registry hydration. An exact
    collection limits the query to those agent IDs. Active assignment names
    require the agent, assignment row, and catalog tool to all be active.

    ``session`` shares one caller-owned session so batched authority reads pay a
    single connection checkout instead of one per query.
    """
    rows = await _load_active_agent_tool_rows(db, agent_ids, session=session, mcp_runtime=mcp_runtime)
    if mcp_runtime is not None and rows:
        mcp_runtime.mcp_runtime_cache.observe_authorization(
            mcp_runtime.mcp_cache_key("")[:4],
            rows[0].mcp_authorization_generation,
            authority_agent_id=rows[0].agent_id,
        )
    return _active_agent_tool_assignments_from_rows(rows)


@dataclass(frozen=True)
class ActiveAgentToolCatalog:
    assignments: dict[str, ActiveAgentToolAssignments]
    tools: dict[str, ToolData]
    assignment_policies: dict[str, dict[str, Any]]


def agent_tool_catalog_from_rows(rows: list[Any]) -> ActiveAgentToolCatalog:
    """Project buffered authority, definitions and policies after releasing the lease."""
    assignments = _active_agent_tool_assignments_from_rows(rows)
    tools: dict[str, ToolData] = {}
    policies: dict[str, dict[str, Any]] = {agent_id: {} for agent_id in assignments}
    for row in rows:
        if row.tool_name is not None:
            if row.tool_name not in tools:
                contract = row.tool_contract
                tools[row.tool_name] = ToolData(
                    id=str(row.tool_id),
                    name=row.tool_name,
                    description=contract["description"],
                    function_code=contract["function_code"],
                    configuration={} if row.catalog_config is None else row.catalog_config,
                    created_by_user_id=contract["created_by_user_id"],
                    is_public=contract["is_public"],
                    source=contract["source"],
                    created_at=row.tool_created_at,
                    updated_at=row.tool_updated_at,
                    metadata={} if row.tool_metadata is None else row.tool_metadata,
                )
            policies[row.agent_id][row.tool_name] = row.assignment_config
    return ActiveAgentToolCatalog(assignments, tools, policies)


async def _load_active_agent_tool_rows(
    db: Any,
    agent_ids: Collection[str] | None,
    *,
    session: Any | None,
    include_catalog: bool = False,
    mcp_runtime: "ToolRuntimeContext | None" = None,
) -> list[Any]:
    requested_ids = list(agent_ids) if agent_ids is not None else None
    if requested_ids == []:
        return []

    authorization_column = ""
    parameters: dict[str, Any] = {"agent_ids": requested_ids}
    if mcp_runtime is not None:
        parameters.update(
            mcp_user_id=mcp_runtime.identity.user_id,
            access_checked_at=utc_now_aware(),
            projection_max_stale=MCP_TOOL_PROJECTION_MAX_STALE_SECONDS,
            unsettled_access_seconds=UNSETTLED_TOOL_ACCESS_SECONDS,
        )
        authorization_column = f"""
            , CASE WHEN row_number() OVER (PARTITION BY a.id ORDER BY t.name) = 1 THEN (
                SELECT COALESCE(jsonb_agg(jsonb_build_array(
                    s.id, s.updated_at, s.available, credential.id, credential.updated_at, credential.status,
                    credential.oauth_grant_id, credential.tool_projection_refreshed_at,
                    {TOOL_ACCESS_IS_CURRENT}
                ) ORDER BY s.id, credential.id), '[]'::jsonb)
                FROM mcp_servers s
                LEFT JOIN mcp_credentials credential ON credential.server_id = s.id AND (
                    credential.credential_scope = 'tenant' OR
                    (credential.credential_scope = 'user' AND credential.user_id = CAST(:mcp_user_id AS text)))
                WHERE ({_EFFECTIVE_SERVER_ASSIGNMENT})
            ) END AS mcp_authorization_generation
        """  # noqa: S608  # QRY-5[module-constant]: only the module constants TOOL_ACCESS_IS_CURRENT and _EFFECTIVE_SERVER_ASSIGNMENT are interpolated; values bound
    catalog_columns = (
        """
            , t.created_at AS tool_created_at, t.updated_at AS tool_updated_at,
              t.extra_metadata AS tool_metadata
    """
        if include_catalog
        else ""
    )
    async with session_scope(db, session) as scoped_session:
        result = await scoped_session.execute(
            assignment_text(f"""
                SELECT
                    a.id AS agent_id,
                    a.name AS agent_name,
                    t.id AS tool_id,
                    a.updated_at AS agent_updated_at,
                    t.name AS tool_name,
                    at.config AS assignment_config,
                    t.configuration AS catalog_config,
                    jsonb_build_object(
                        'id', t.id,
                        'name', t.name,
                        'source', t.source,
                        'description', t.description,
                        'function_code', t.function_code,
                        'created_by_user_id', t.created_by_user_id,
                        'is_public', t.is_public
                    ) AS tool_contract
                    {catalog_columns}
                    {authorization_column}
                FROM agents a
                LEFT JOIN agent_tools at
                  ON at.agent_id = a.id
                 AND at.archived_at IS NULL
                LEFT JOIN tools t
                  ON t.id = at.tool_id
                 AND (t.available = true AND t.archived_at IS NULL)
                WHERE a.archived_at IS NULL
                  AND (
                    CAST(:agent_ids AS text[]) IS NULL
                    OR a.id = ANY(CAST(:agent_ids AS text[]))
                  )
                ORDER BY a.id, t.name
            """),  # noqa: S608  # QRY-5[literal-fragment]: catalog_columns/authorization_column are fixed fragments built above
            parameters,
        )
        return list(result.fetchall())


def _active_agent_tool_assignments_from_rows(rows: list[Any]) -> dict[str, ActiveAgentToolAssignments]:
    tools_by_agent_id: dict[str, list[tuple[str, str]]] = {}
    fingerprints_by_agent_id: dict[str, list[tuple[str, str]]] = {}
    agent_names_by_id: dict[str, str] = {}
    agent_updated_at_by_id: dict[str, str] = {}
    for row in rows:
        agent_id = str(row.agent_id)
        agent_names_by_id[agent_id] = str(row.agent_name)
        tools = tools_by_agent_id.setdefault(agent_id, [])
        fingerprints = fingerprints_by_agent_id.setdefault(agent_id, [])
        agent_updated_at_by_id[agent_id] = str(row.agent_updated_at)
        if row.tool_name is not None:
            # Assignment rows survive refresh so a rediscovered tool retains
            # its policy. Only an active remote catalog entry grants runtime
            # authority, including on cache hits and dispatch rechecks.
            if (
                row.tool_contract.get("source") == MCP_SERVER_TOOL_SOURCE
                and parse_mcp_tool_configuration(row.catalog_config).catalog_status != "active"
            ):
                continue
            tool_name = str(row.tool_name)
            tools.append((str(row.tool_id), tool_name))
            fingerprints.append((tool_name, _tool_authority_fingerprint(row)))

    return {
        agent_id: ActiveAgentToolAssignments(
            agent_id=agent_id,
            agent_name=agent_names_by_id[agent_id],
            tool_ids=tuple(tool_id for tool_id, _tool_name in tools_by_agent_id[agent_id]),
            tool_fingerprints=tuple(fingerprints_by_agent_id[agent_id]),
            agent_updated_at=agent_updated_at_by_id[agent_id],
        )
        for agent_id in agent_names_by_id
    }


def run_tool_fingerprint(tool: ToolData) -> str:
    """Pin code identity and tenant execution policy, excluding display metadata."""
    payload = {
        "id": tool.id,
        "name": tool.name,
        "source": tool.source,
        "description": tool.description,
        "function_code": tool.function_code,
        "configuration": {key: value for key, value in tool.configuration.items() if key != "display_name"},
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


async def require_active_run_tools(
    db: Any,
    agent_id: str,
    expected: Mapping[str, str],
    *,
    session: Any | None = None,
) -> None:
    """Recheck a trusted run grant under the same locks as assigned tools."""
    if not expected:
        return
    async with session_scope(db, session) as scoped:
        active_agent = await scoped.scalar(
            text("SELECT id FROM agents WHERE id = :id AND archived_at IS NULL"), {"id": agent_id}
        )
        tools = await ToolCatalogReader.list_tools_by_names(sorted(expected), session=scoped)
    live = {
        tool.name: run_tool_fingerprint(tool)
        for tool in tools
        if tool.name in RUN_RESOURCE_TOOL_LABELS and tool.source == "system"
    }
    unavailable = {name for name, fingerprint in expected.items() if live.get(name) != fingerprint}
    if not active_agent:
        unavailable.update(expected)
    if unavailable:
        raise AgentToolAuthorityError(unavailable)


async def require_active_agent_tools(
    db: Any,
    agent_id: str,
    tool_names: Collection[str],
    expected_fingerprints: Mapping[str, str] | None = None,
    *,
    session: Any | None = None,
    runtime_fingerprints: Mapping[str, str] | None = None,
    mcp_runtime: "ToolRuntimeContext | None" = None,
) -> None:
    """Recheck assigned authority and narrowly scoped Standard run grants."""
    requested = set(tool_names)
    if runtime_fingerprints is not None and (runtime_names := requested.intersection(runtime_fingerprints)):
        await require_active_run_tools(
            db, agent_id, {name: runtime_fingerprints[name] for name in runtime_names}, session=session
        )
        requested -= runtime_names
    if not requested:
        return
    assignments = (
        await get_active_agent_tool_assignments(db, [agent_id], session=session, mcp_runtime=mcp_runtime)
    ).get(agent_id)
    active = set(assignments.tool_names) if assignments is not None else set()
    unavailable = requested - active
    if assignments is not None and expected_fingerprints is not None:
        live_fingerprints = dict(assignments.tool_fingerprints)
        unavailable.update(
            tool_name
            for tool_name in requested
            if expected_fingerprints.get(tool_name) != live_fingerprints.get(tool_name)
        )
    if unavailable:
        raise AgentToolAuthorityError(unavailable)


async def get_active_agent_tool_counts(
    db: Any, agent_ids: Collection[str] | None = None, *, session: Any | None = None
) -> dict[str, int]:
    """Count catalog-visible active direct tools without loading execution-policy payloads."""
    requested_ids = list(agent_ids) if agent_ids is not None else None
    if requested_ids == []:
        return {}
    hidden_tool_names = sorted(contributed_resources.hidden_catalog_tool_names())
    async with session_scope(db, session) as scoped_session:
        result = await scoped_session.execute(
            text("""
                SELECT a.id, count(t.id) AS tool_count
                FROM agents a
                LEFT JOIN agent_tools at ON at.agent_id = a.id AND at.archived_at IS NULL
                LEFT JOIN tools t
                  ON t.id = at.tool_id AND t.available = true AND t.archived_at IS NULL
                 AND t.name <> ALL(CAST(:hidden_tool_names AS text[]))
                WHERE a.archived_at IS NULL
                  AND (CAST(:agent_ids AS text[]) IS NULL OR a.id = ANY(CAST(:agent_ids AS text[])))
                GROUP BY a.id
            """),
            {"agent_ids": requested_ids, "hidden_tool_names": hidden_tool_names},
        )
        rows = result.all()
    return {row.id: row.tool_count for row in rows}
