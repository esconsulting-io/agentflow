"""Transaction-scoped execution-start authorization.

Execution permission is read from PostgreSQL immediately before a side effect,
but a read followed by execution is otherwise vulnerable to a concurrent
assignment, catalog, or relationship mutation. These helpers use the same
transaction-scoped advisory locks as the catalog writers, validate under that
lock, and commit the authorization decision before the executable starts.
"""

from collections.abc import Collection, Mapping
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, AsyncIterator

from agentflow_core.catalog.agent_relationship_authority_service import require_active_sub_agent_relationships
from agentflow_core.catalog.agent_tool_assignment_service import require_active_agent_tools
from agentflow_core.catalog.execution_locks import relationship_lock_key, tool_lock_keys
from agentflow_core.database import connection
from agentflow_core.database.catalog_locks import acquire_locks
from agentflow_core.utils.db_session import write_scope

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from agentflow_core.execution.runtime_context import ToolRuntimeContext


@asynccontextmanager
async def execution_guard(
    *,
    agent_id: str | None = None,
    tool_names: Collection[str] = (),
    expected_tool_fingerprints: Mapping[str, str] | None = None,
    runtime_tool_fingerprints: Mapping[str, str] | None = None,
    parent_agent_id: str | None = None,
    child_agent_ids: Collection[str] = (),
    expected_relationship_fingerprints: Mapping[str, str] | None = None,
    mcp_runtime: "ToolRuntimeContext | None" = None,
    session: "AsyncSession | None" = None,
) -> AsyncIterator[None]:
    """Atomically validate permission and linearize the execution start.

    Callers without a persisted database identity are in-memory execution
    paths (for example isolated protocol tests), so there is no database guard
    to acquire for them. The transaction commits before yielding: mutations
    after that commit apply to future dispatches and never retain a tenant-pool
    connection for an external tool or child-agent run.

    A caller that passes ``session`` must hold an open transaction on it. The
    locks and validation then join that transaction, and the caller's commit
    is what releases the locks and publishes the decision.
    """
    requested_tools = tuple(sorted(set(tool_names)))
    requested_children = tuple(sorted(set(child_agent_ids)))
    if agent_id is None and requested_tools:
        raise ValueError("agent_id is required when tool_names are provided")
    if parent_agent_id is None and requested_children:
        raise ValueError("parent_agent_id is required when child_agent_ids are provided")
    if agent_id is None and parent_agent_id is None:
        yield
        return

    lock_keys: list[str] = []
    if agent_id is not None:
        lock_keys.extend(tool_lock_keys(agent_id, requested_tools))
    if parent_agent_id is not None:
        # Child executions can acquire their own agent locks on another
        # connection. Keep this outer guard scoped to relationship rows to
        # avoid deadlocking nested execution guards.
        lock_keys.extend(relationship_lock_key(parent_agent_id, child_id) for child_id in requested_children)

    db = await connection.get_database()
    async with write_scope(db, session) as guard_session:
        await acquire_locks(guard_session, lock_keys)
        if agent_id is not None:
            await require_active_agent_tools(
                db,
                agent_id,
                requested_tools,
                expected_tool_fingerprints,
                session=guard_session,
                runtime_fingerprints=runtime_tool_fingerprints,
                mcp_runtime=mcp_runtime,
            )
        if parent_agent_id is not None:
            await require_active_sub_agent_relationships(
                db,
                parent_agent_id,
                requested_children,
                expected_relationship_fingerprints,
                session=guard_session,
            )

    yield


@asynccontextmanager
async def execution_start_guard(
    *,
    parent_agent_id: str,
    child_agent_ids: Collection[str],
    expected_relationship_fingerprints: Mapping[str, str] | None = None,
) -> AsyncIterator[None]:
    """Relationship-only spelling of :func:`execution_guard` for child dispatch."""
    async with execution_guard(
        parent_agent_id=parent_agent_id,
        child_agent_ids=child_agent_ids,
        expected_relationship_fingerprints=expected_relationship_fingerprints,
    ):
        yield


__all__ = [
    "execution_guard",
    "execution_start_guard",
]
