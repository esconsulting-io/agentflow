"""Private, non-serialized MCP authorization snapshots for one executing agent turn."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, TypeVar

if TYPE_CHECKING:
    from agentflow_core.execution.oauth_continuation import GrantIdentity
    from agentflow_core.mcp_contract import McpServerRecord

T = TypeVar("T")
CacheKey = tuple[str | None, str | None, str | None, str | None, str]


@dataclass
class McpRuntimeCache:
    """Shared across calls, never across identities/agents/root runs or queued execution.

    Definitions are turn snapshots. The mandatory fresh execution guard fences authorization changes;
    OAuth refresh or rejection evicts credential and access together. Transport DNS pinning remains live.
    """

    revisions: dict[tuple[str | None, ...], int] = field(default_factory=dict, repr=False)
    generations: dict[tuple[str | None, ...], object] = field(default_factory=dict, repr=False)
    servers: dict[CacheKey, McpServerRecord] = field(default_factory=dict, repr=False)
    credentials: dict[CacheKey, GrantIdentity | None] = field(default_factory=dict, repr=False)
    access: dict[CacheKey, frozenset[tuple[str, str]]] = field(default_factory=dict, repr=False)
    healthy: set[CacheKey] = field(default_factory=set, repr=False)
    locks: dict[CacheKey, asyncio.Lock] = field(default_factory=dict, repr=False)

    def observe_authorization(
        self, scope: tuple[str | None, ...], generation: object, *, authority_agent_id: str
    ) -> None:
        """Evict snapshots when the mandatory fresh execution guard observes a mutation."""
        observation_key = (*scope, authority_agent_id)
        if observation_key in self.generations and self.generations[observation_key] == generation:
            return
        self.generations[observation_key] = generation
        self.revisions[scope] = self.revisions.get(scope, 0) + 1
        for values in (self.servers, self.credentials, self.access):
            for key in tuple(values):
                if key[:4] == scope:
                    values.pop(key)
        self.healthy.difference_update(key for key in tuple(self.healthy) if key[:4] == scope)

    async def resolve(self, values: dict[CacheKey, T], key: CacheKey, load: Callable[[], Awaitable[T]]) -> T:
        async with self.locks.setdefault(key, asyncio.Lock()):
            if key in values:
                return values[key]
            generation = self.revisions.get(key[:4], 0)
            loaded = await load()
            # A concurrent, later dispatch may have observed a revocation while this read was in flight.
            if self.revisions.get(key[:4], 0) == generation:
                values[key] = loaded
            return loaded

    def invalidate_credentials(self, key: CacheKey) -> None:
        self.credentials.pop(key, None)
        self.access.pop(key, None)
