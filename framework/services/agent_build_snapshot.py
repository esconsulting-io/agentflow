"""Read the reachable execution catalog before constructing any runtime objects."""

import asyncio
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select, text

from framework.bootstrap.catalog_readiness import catalog_revision, require_catalog_ready
from framework.database.connection import get_current_tenant
from framework.database.migration_models import Agent as AgentRow
from framework.models.agent_models import AgentConfig
from framework.services.agent_relationship_authority_service import (
    ActiveSubAgentRelationship,
    get_active_sub_agent_relationships,
)
from framework.services.agent_tool_assignment_service import (
    ActiveAgentToolAssignments,
    ActiveAgentToolCatalog,
    _load_active_agent_tool_rows,
    agent_tool_catalog_from_rows,
)
from framework.services.tool_service import ToolData


@dataclass(frozen=True)
class AgentBuildSnapshot:
    configs: dict[str, AgentConfig]
    assignments: dict[str, ActiveAgentToolAssignments]
    relationships: dict[str, tuple[ActiveSubAgentRelationship, ...]]
    knowledge_bases: dict[str, list[str]]
    tools: dict[str, ToolData]
    catalog_policies: dict[str, list[ToolData]]
    assignment_policies: dict[str, dict[str, Any]]
    # Agents whose own rows are malformed. The build of that agent raises; a
    # reachable agent that is never built (integration-gated) cannot fail the root.
    errors: dict[str, str] = field(default_factory=dict)


@dataclass
class _PendingSnapshot:
    task: asyncio.Task[AgentBuildSnapshot]
    waiters: int = 0


_inflight: dict[tuple[asyncio.AbstractEventLoop, int, str | None, str, str, bool], _PendingSnapshot] = {}


async def load_agent_build_snapshot(db: Any, root_id: str, *, admit: bool = False) -> AgentBuildSnapshot:
    """Coalesce overlapping reads, with independently owned data for every build.

    Completed snapshots are never cached: the next independent access reads
    current authority. Cancelling one waiter keeps a needed shared read alive;
    cancelling the final waiter cancels and drains its DB task.

    ``admit`` is passed only by the registry entry path. An admitted read and an
    unadmitted one are never shared: neither may inherit the other's outcome.
    """
    key = (asyncio.get_running_loop(), id(db), get_current_tenant(), catalog_revision(), root_id, admit)
    pending = _inflight.get(key)
    if pending is None or pending.task.done():
        pending = _PendingSnapshot(asyncio.create_task(_read_agent_build_snapshot(db, root_id, admit=admit)))
        _inflight[key] = pending
    pending.waiters += 1
    try:
        snapshot = await asyncio.shield(pending.task)
        # Earlier waiters receive copies; the final waiter owns the original.
        # No await separates ownership selection from decrement/removal below.
        return snapshot if pending.waiters == 1 else deepcopy(snapshot)
    finally:
        pending.waiters -= 1
        if pending.waiters == 0:
            if _inflight.get(key) is pending:
                del _inflight[key]
            if not pending.task.done():
                pending.task.cancel()
            await asyncio.gather(pending.task, return_exceptions=True)


async def _read_agent_build_snapshot(db: Any, root_id: str, *, admit: bool = False) -> AgentBuildSnapshot:
    """Four bounded reads on one lease, plus durable readiness admission when asked.

    Readiness admission belongs to the registry/request entry, which passes
    ``admit``. Follow-ups, the batch fallback and lazy sub-agent loads build
    without it, as they did before this snapshot existed: an unready catalog
    must not fail work that was already admitted.

    REPEATABLE READ prevents a mix of assignment/policy versions across the
    reads. The transaction is released before tool materialization, integration
    availability checks, or prompt/provider work. Dispatch still rechecks live
    authority; this snapshot is owned by one build, never cached across users.
    """
    async with db.async_session_factory() as session:
        # Set here, not only by the readiness read: an unadmitted read needs the
        # same single snapshot. The level rides on BEGIN, so it adds no statement.
        await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        if admit:
            await require_catalog_ready(db, session=session)
        reachable = text("""
            WITH RECURSIVE reachable(id) AS (
                SELECT id FROM agents WHERE id = :root_id AND is_active = true
                UNION
                SELECT child.id FROM reachable parent
                JOIN agent_subagents rel ON rel.parent_id = parent.id AND rel.is_active = true
                JOIN agents child ON child.id = rel.child_id AND child.is_active = true
            ) SELECT id FROM reachable
        """)
        rows = (
            (await session.execute(select(AgentRow).where(AgentRow.id.in_(reachable)).params(root_id=root_id)))
            .scalars()
            .all()
        )
        ids = [row.id for row in rows]
        if not ids:
            return AgentBuildSnapshot({}, {}, {}, {}, {}, {}, {})
        tool_rows = await _load_active_agent_tool_rows(db, ids, session=session, include_catalog=True)
        errors: dict[str, str] = {}
        try:
            relationships = await get_active_sub_agent_relationships(db, ids, session=session)
        except ValueError:
            # One malformed child row fails the set-wise projection. Re-read per
            # parent on this lease so only that parent's build is refused.
            relationships = {}
            for agent_id in ids:
                try:
                    relationships.update(await get_active_sub_agent_relationships(db, [agent_id], session=session))
                except ValueError as exc:
                    errors[agent_id] = str(exc)
        knowledge_bases = await db.get_knowledge_bases_by_agent_ids(ids, session=session)
    configs: dict[str, AgentConfig] = {}
    for row in rows:
        try:
            configs[row.id] = db._agent_to_data(row)
        except (AttributeError, TypeError, ValueError) as exc:
            errors.setdefault(row.id, f"Agent '{row.id}' has a malformed configuration row: {exc}")
    try:
        catalog = agent_tool_catalog_from_rows(tool_rows)
    except ValueError:
        catalog = ActiveAgentToolCatalog({}, {}, {})
        rows_by_agent: dict[str, list[Any]] = {}
        for tool_row in tool_rows:
            rows_by_agent.setdefault(str(tool_row.agent_id), []).append(tool_row)
        for agent_id, agent_rows in rows_by_agent.items():
            try:
                agent_catalog = agent_tool_catalog_from_rows(agent_rows)
            except ValueError as exc:
                errors.setdefault(agent_id, str(exc))
                continue
            catalog.assignments.update(agent_catalog.assignments)
            catalog.assignment_policies.update(agent_catalog.assignment_policies)
            for name, tool in agent_catalog.tools.items():
                catalog.tools.setdefault(name, tool)
    assignments = catalog.assignments
    catalog_policies = {
        agent_id: [catalog.tools[name] for name in assignment.tool_names]
        for agent_id, assignment in assignments.items()
    }
    return AgentBuildSnapshot(
        configs,
        assignments,
        relationships,
        knowledge_bases,
        catalog.tools,
        catalog_policies,
        catalog.assignment_policies,
        errors,
    )
