"""Transaction-scoped advisory lock keys shared by catalog writers and the execution guard.

Catalog, assignment and relationship writers take these locks before mutating,
and :mod:`framework.services.execution_guard` takes the same keys before it
validates execution authority, so both sides linearize on one lock order.
"""

from collections.abc import Collection, Iterable
from typing import Any

from sqlalchemy import text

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


__all__ = [
    "RESOURCE_DEPENDENCY_EDIT_LOCK",
    "acquire_locks",
    "agent_lock_key",
    "cycle_lock_key",
    "relationship_lock_key",
    "relationship_lock_keys",
    "tool_lock_key",
    "tool_lock_keys",
]
