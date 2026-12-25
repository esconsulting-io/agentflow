"""Compose resource lock sets for tool and relationship execution guards."""

from collections.abc import Collection

from agentflow_core.database.catalog_locks import agent_lock_key, tool_lock_key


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


__all__ = ["cycle_lock_key", "relationship_lock_key", "relationship_lock_keys", "tool_lock_keys"]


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
