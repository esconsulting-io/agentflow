"""Read the reachable execution catalog before constructing any runtime objects."""

import asyncio
from copy import deepcopy
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from sqlalchemy import String, func, select, text
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.orm import aliased

from agentflow_core.catalog.agent_mapping import agent_model_to_config
from agentflow_core.catalog.agent_relationship_authority_service import (
    ActiveSubAgentRelationship,
    sub_agent_relationships_from_rows,
)
from agentflow_core.catalog.agent_tool_assignment_service import (
    ActiveAgentToolAssignments,
    ActiveAgentToolCatalog,
    _load_active_agent_tool_rows,
    agent_tool_catalog_from_rows,
)
from agentflow_core.database.agent_assignment_store import AgentAssignmentStore
from agentflow_core.database.connection import get_current_tenant
from agentflow_core.database.migration_models import Agent as AgentRow, AgentSubagents
from agentflow_core.database.proposed_assignments import proposed_setup_sha256
from agentflow_core.models.agent_models import AgentConfig
from agentflow_core.models.tool_data import ToolData
from agentflow_core.utils.db_session import session_scope
from agentflow_core.utils.loop_local import LoopLocal
from agentflow_core.utils.shared_read import SharedRead

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

_REACHABLE_AGENT_IDS = (
    text("""
    WITH RECURSIVE reachable(id) AS (
        SELECT id FROM agents WHERE id = :root_id AND archived_at IS NULL
        UNION
        SELECT child.id FROM reachable parent
        JOIN agent_subagents rel ON rel.parent_id = parent.id AND rel.archived_at IS NULL
        JOIN agents child ON child.id = rel.child_id AND child.archived_at IS NULL
    ) SELECT id FROM reachable
""")
    .columns(id=String)
    .cte("reachable_agent_ids")
)
_CHILD_AGENT = aliased(AgentRow)
_ACTIVE_CHILD_IDS = (
    select(
        AgentSubagents.parent_id,
        func.jsonb_agg(
            aggregate_order_by(func.jsonb_build_array(_CHILD_AGENT.id, AgentSubagents.config), _CHILD_AGENT.id)
        ).label("child_ids"),
    )
    .join(_CHILD_AGENT, _CHILD_AGENT.id == AgentSubagents.child_id)
    .where(
        AgentSubagents.live(),
        _CHILD_AGENT.archived_at.is_(None),
        AgentSubagents.parent_id.in_(select(_REACHABLE_AGENT_IDS.c.id)),
    )
    .group_by(AgentSubagents.parent_id)
    .subquery()
)
_AGENT_GRAPH_QUERY = (
    select(AgentRow, _ACTIVE_CHILD_IDS.c.child_ids)
    .outerjoin(_ACTIVE_CHILD_IDS, _ACTIVE_CHILD_IDS.c.parent_id == AgentRow.id)
    .where(AgentRow.id.in_(select(_REACHABLE_AGENT_IDS.c.id)))
)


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


# Per loop: the shared read each (database, tenant, root, proposed setup) currently has in flight.
_inflight: LoopLocal[dict[tuple[int, str | None, str, str | None], SharedRead[AgentBuildSnapshot]]] = LoopLocal(dict)


async def load_agent_build_snapshot(db: Any, root_id: str) -> AgentBuildSnapshot:
    """Coalesce overlapping reads, with independently owned data for every build.

    Completed snapshots are never cached: the next independent access reads
    current authority. Cancelling one waiter keeps a needed shared read alive;
    cancelling the final waiter cancels and drains its DB task.
    """
    inflight = _inflight.get()
    key = (id(db), get_current_tenant(), root_id, proposed_setup_sha256())
    pending = inflight.get(key)
    if pending is None or pending.closing or pending.task.done():
        pending = SharedRead(asyncio.create_task(_read_agent_build_snapshot(db, root_id)))
        inflight[key] = pending
    try:
        async with pending.join() as snapshot:
            # Earlier waiters receive copies; the final waiter owns the original.
            return snapshot if pending.waiters == 1 else deepcopy(snapshot)
    finally:
        if pending.waiters == 0 and inflight.get(key) is pending:
            del inflight[key]


async def _read_agent_build_snapshot(
    db: Any, root_id: str, *, session: "AsyncSession | None" = None
) -> AgentBuildSnapshot:
    """Three bounded reads on one lease.

    REPEATABLE READ prevents a mix of assignment/policy versions across the
    reads. The transaction is released before tool materialization, integration
    availability checks, or prompt/provider work. Dispatch still rechecks live
    authority; this snapshot is owned by one build, never cached across users.

    A caller's ``session`` is joined as is, so its transaction (not a fresh REPEATABLE READ one) bounds the reads.
    The coalesced ``load_agent_build_snapshot`` serves several waiters and always reads on its own lease.
    """
    async with session_scope(db, session) as read_session:
        if session is None:
            # The level rides on BEGIN, so it adds no statement.
            await read_session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        rows = (await read_session.execute(_AGENT_GRAPH_QUERY, {"root_id": root_id})).all()
        ids = [row.id for row, _children in rows]
        if not ids:
            return AgentBuildSnapshot({}, {}, {}, {}, {}, {}, {})
        tool_rows = await _load_active_agent_tool_rows(db, ids, session=read_session, include_catalog=True)
        knowledge_bases = await AgentAssignmentStore(db).get_knowledge_bases_by_agent_ids(ids, session=read_session)
    # Nodes and active edges share one read. Child policy data already belongs
    # to these detached node rows; do not fetch/deserialize it a second time.
    agent_rows = {row.id: row for row, _children in rows}
    errors: dict[str, str] = {}
    relationships: dict[str, tuple[ActiveSubAgentRelationship, ...]] = {}
    for parent, children in rows:
        relationship_rows = []
        for child_id, config in children or ():
            child = agent_rows[child_id]
            relationship_rows.append((parent.id, child_id, child.name, child.extra_metadata, child.updated_at, config))
        # Projected per parent so one malformed child row refuses only that
        # parent's build; the rows are already in memory, so this adds no read.
        try:
            relationships.update(sub_agent_relationships_from_rows([parent.id], relationship_rows))
        except ValueError as exc:
            errors[parent.id] = str(exc)
    configs: dict[str, AgentConfig] = {}
    for agent_id, row in agent_rows.items():
        try:
            configs[agent_id] = agent_model_to_config(row)
        except (AttributeError, TypeError, ValueError) as exc:
            errors.setdefault(agent_id, f"Agent '{agent_id}' has a malformed configuration row: {exc}")
    try:
        catalog = agent_tool_catalog_from_rows(tool_rows)
    except ValueError:
        catalog = ActiveAgentToolCatalog({}, {}, {})
        rows_by_agent: dict[str, list[Any]] = {}
        for tool_row in tool_rows:
            rows_by_agent.setdefault(str(tool_row.agent_id), []).append(tool_row)
        for agent_id, agent_tool_rows in rows_by_agent.items():
            try:
                agent_catalog = agent_tool_catalog_from_rows(agent_tool_rows)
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
