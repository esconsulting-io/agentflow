"""Transaction-scoped execution-start authorization.

Execution permission is read from PostgreSQL immediately before a side effect,
but a read followed by execution is otherwise vulnerable to a concurrent
assignment, catalog, or relationship mutation. These helpers use the same
transaction-scoped advisory locks as the catalog writers, validate under that
lock, and commit the authorization decision before the executable starts.
"""

from collections.abc import Collection, Iterable, Mapping
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, AsyncIterator

from sqlalchemy import text

from framework.services.agent_relationship_authority_service import require_active_sub_agent_relationships
from framework.services.agent_tool_assignment_service import require_active_agent_tools

if TYPE_CHECKING:
    from framework.tools.runtime_context import ToolRuntimeContext

# Rare dependency-definition mutations serialize with each other; assignments
# instead share-lock their concrete resource rows and remain concurrent.
# Catalog writers hold the ownership activation SHARE guard before this mutex,
# so an operator drain cannot overtake writers queued for dependency edits.
RESOURCE_DEPENDENCY_EDIT_LOCK = "resource-dependency-edit"


def agent_lock_key(agent_id: str) -> str:
    return f"agent:{agent_id}"


def tool_lock_key(tool_name: str) -> str:
    return f"tool:{tool_name}"


def relationship_lock_key(parent_id: str, child_id: str) -> str:
    return f"relationship:{parent_id}:{child_id}"


def cycle_lock_key(parent_id: str, child_id: str) -> str:
    low, high = sorted((parent_id, child_id))
    return f"subagent-cycle:{low}:{high}"


def tool_lock_keys(agent_id: str, tool_names: Collection[str]) -> tuple[str, ...]:
    return tuple(
        sorted(
            {
                agent_lock_key(agent_id),
                *(tool_lock_key(tool_name) for tool_name in tool_names),
            }
        )
    )


def relationship_lock_keys(parent_id: str, child_ids: Collection[str]) -> tuple[str, ...]:
    return tuple(
        sorted(
            {
                agent_lock_key(parent_id),
                *(
                    key
                    for child_id in child_ids
                    for key in (
                        agent_lock_key(child_id),
                        relationship_lock_key(parent_id, child_id),
                    )
                ),
            }
        )
    )


async def acquire_locks(session: Any, lock_keys: Iterable[str]) -> None:
    """Acquire a sorted, de-duplicated set of transaction-scoped locks."""
    ordered_keys = sorted(set(lock_keys))
    if not ordered_keys:
        return

    await session.execute(
        text(
            """
            SELECT pg_advisory_xact_lock(hashtext(ordered_locks.lock_key))
            FROM unnest(CAST(:lock_keys AS text[])) AS ordered_locks(lock_key)
            ORDER BY ordered_locks.lock_key
            """
        ),
        {"lock_keys": ordered_keys},
    )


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
) -> AsyncIterator[None]:
    """Atomically validate permission and linearize the execution start.

    Callers without a persisted database identity are in-memory execution
    paths (for example isolated protocol tests), so there is no database guard
    to acquire for them. The transaction commits before yielding: mutations
    after that commit apply to future dispatches and never retain a tenant-pool
    connection for an external tool or child-agent run.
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

    from framework.database.connection import get_database  # noqa: PLC0415  # LAYER-1: cycle with database.connection

    lock_keys: list[str] = []
    if agent_id is not None:
        lock_keys.extend(tool_lock_keys(agent_id, requested_tools))
    if parent_agent_id is not None:
        # Child executions can acquire their own agent locks on another
        # connection. Keep this outer guard scoped to relationship rows to
        # avoid deadlocking nested execution guards.
        lock_keys.extend(relationship_lock_key(parent_agent_id, child_id) for child_id in requested_children)

    db = await get_database()
    async with db.async_session_factory() as session:
        await acquire_locks(session, lock_keys)
        if agent_id is not None:
            await require_active_agent_tools(
                db,
                agent_id,
                requested_tools,
                expected_tool_fingerprints,
                session=session,
                runtime_fingerprints=runtime_tool_fingerprints,
                mcp_runtime=mcp_runtime,
            )
        if parent_agent_id is not None:
            await require_active_sub_agent_relationships(
                db,
                parent_agent_id,
                requested_children,
                expected_relationship_fingerprints,
                session=session,
            )
        await session.commit()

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
    "acquire_locks",
    "agent_lock_key",
    "cycle_lock_key",
    "execution_guard",
    "execution_start_guard",
    "relationship_lock_key",
    "relationship_lock_keys",
    "tool_lock_key",
    "tool_lock_keys",
]
