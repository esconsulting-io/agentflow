"""Load core memories for a prompt independently of memory mutations."""

from dataclasses import dataclass
from typing import TypedDict

from agentflow_core.database.base import (
    MemoryData,
)
from agentflow_core.database.connection import get_database
from agentflow_core.execution.runtime_partition import current_personal_scope_partition
from agentflow_core.memory.store import MemoryStore
from agentflow_core.utils.prompt_read_budget import prompt_database_read


async def get_memory_store() -> MemoryStore:
    return MemoryStore(await get_database())


@dataclass(frozen=True, slots=True)
class MemoryScopePartition:
    """An explicit Memory partition for work that outlives request context."""

    scope_partition_key: str | None

    def __post_init__(self) -> None:
        value = self.scope_partition_key
        if value is not None and (not isinstance(value, str) or not value or value != value.strip()):
            raise ValueError("scope_partition_key must be a non-empty exact string or null")


class _PartitionKwargs(TypedDict, total=False):
    scope_partition_key: str | None


def _resolved_partition_kwargs(partition: MemoryScopePartition | None) -> _PartitionKwargs:
    """Database partition kwargs: the explicit partition, else the request's personal partition (omitted when none)."""
    if partition is not None:
        return {"scope_partition_key": partition.scope_partition_key}
    runtime_partition = current_personal_scope_partition()
    return {"scope_partition_key": runtime_partition} if runtime_partition is not None else {}


async def list_prompt_core_memories(
    user_id: str,
    *,
    agent_id: str | None,
    include_user_core: bool,
    include_agent_core: bool,
    partition: MemoryScopePartition | None = None,
) -> list[MemoryData]:
    """Load enabled prompt memory scopes together; never retain mutable facts."""
    if not include_user_core and not (include_agent_core and agent_id):
        return []
    partition_kwargs = _resolved_partition_kwargs(partition)
    store = await get_memory_store()
    async with prompt_database_read(store.db):
        return await store.list_prompt_core_memories(
            user_id,
            agent_id=agent_id,
            include_user_core=include_user_core,
            include_agent_core=include_agent_core,
            **partition_kwargs,
        )
