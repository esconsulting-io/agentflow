"""Transaction-scoped advisory lock keys shared by catalog writers and the execution guard.

Catalog, assignment and relationship writers take these locks before mutating,
and :mod:`framework.services.execution_guard` takes the same keys before it
validates execution authority, so both sides linearize on one lock order.
"""

from collections.abc import Iterable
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
