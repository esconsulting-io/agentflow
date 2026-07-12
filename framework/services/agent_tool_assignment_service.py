"""Canonical reads for active direct tool assignments."""

from collections.abc import AsyncIterator, Collection, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
import hashlib
import json
from typing import Any

from sqlalchemy import text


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
            "catalog_config": catalog_config,
            "tool_updated_at": str(row.tool_updated_at),
        },
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode()).hexdigest()


class MissingActiveAgentToolAssignmentsError(RuntimeError):
    """An active agent disappeared before its tool snapshot was loaded."""


def active_tool_authority(assignments: ActiveAgentToolAssignments) -> tuple[frozenset[str], dict[str, str]]:
    """Project one assignment snapshot to non-capability (tool names, policy fingerprints).

    Capability-only tools (for example reflection) are internal flags, not
    catalog assignments, so they are excluded from the runtime authority
    identity shared by construction, cache validation, and dispatch recheck.
    """
    from framework.registry import tool_registry

    names = frozenset(name for name in assignments.tool_names if not tool_registry.is_capability_tool(name))
    fingerprints = {
        name: fingerprint
        for name, fingerprint in assignments.tool_fingerprints
        if not tool_registry.is_capability_tool(name)
    }
    return names, fingerprints


@asynccontextmanager
async def session_scope(db: Any, session: Any | None) -> AsyncIterator[Any]:
    """Yield a caller-provided session, or open and own one for the call's lifetime.

    Shared by the authority read services so a batched recheck reuses one
    connection instead of opening a session per query.
    """
    if session is not None:
        yield session
        return
    async with db.async_session_factory() as owned_session:
        yield owned_session


def require_active_agent_tool_assignments(
    assignments_by_agent_id: Mapping[str, ActiveAgentToolAssignments],
    agent_id: str,
) -> ActiveAgentToolAssignments:
    """Return one live snapshot or fail when the active-agent invariant broke."""
    assignments = assignments_by_agent_id.get(agent_id)
    if assignments is None:
        raise MissingActiveAgentToolAssignmentsError(f"Active tool assignment snapshot missing for agent '{agent_id}'")
    return assignments


async def get_active_agent_tool_assignments(
    db: Any,
    agent_ids: Collection[str] | None = None,
    *,
    session: Any | None = None,
) -> dict[str, ActiveAgentToolAssignments]:
    """Return active direct tool assignments keyed by active agent ID.

    ``None`` loads every active agent for tenant registry hydration. An exact
    collection limits the query to those agent IDs. Active assignment names
    require the agent, assignment row, and catalog tool to all be active.

    ``session`` shares one caller-owned session so batched authority reads pay a
    single connection checkout instead of one per query.
    """
    requested_ids = list(agent_ids) if agent_ids is not None else None
    if requested_ids == []:
        return {}

    async with session_scope(db, session) as scoped_session:
        result = await scoped_session.execute(
            text("""
                SELECT
                    a.id AS agent_id,
                    a.name AS agent_name,
                    t.id AS tool_id,
                    a.updated_at AS agent_updated_at,
                    t.name AS tool_name,
                    at.config AS assignment_config,
                    t.configuration AS catalog_config,
                    t.updated_at AS tool_updated_at
                FROM agents a
                LEFT JOIN agent_tools at
                  ON at.agent_id = a.id
                 AND at.is_active = true
                LEFT JOIN tools t
                  ON t.id = at.tool_id
                 AND t.is_active = true
                WHERE a.is_active = true
                  AND (
                    CAST(:agent_ids AS text[]) IS NULL
                    OR a.id = ANY(CAST(:agent_ids AS text[]))
                  )
                ORDER BY a.id, t.name
            """),
            {"agent_ids": requested_ids},
        )
        rows = result.fetchall()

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


async def require_active_agent_tools(
    db: Any,
    agent_id: str,
    tool_names: Collection[str],
    expected_fingerprints: Mapping[str, str] | None = None,
    *,
    session: Any | None = None,
) -> None:
    """Fail unless requested tools retain their active assignment and execution policy."""
    requested = set(tool_names)
    if not requested:
        return
    assignments = (await get_active_agent_tool_assignments(db, [agent_id], session=session)).get(agent_id)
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
