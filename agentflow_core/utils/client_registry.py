"""Owner of long-lived transport clients that are rebuilt once closed and drained at shutdown."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Hashable
from typing import Generic, TypeVar

# Optional pools register on import so shutdown never has to import bundled tools.
client_pool_closers: dict[str, Callable[[], Awaitable[None]]] = {}

K = TypeVar("K", bound=Hashable)
T = TypeVar("T")


class ClientRegistry(Generic[K, T]):
    """One open client per key; ``drain`` hands every client to the caller to close and forgets them."""

    __slots__ = ("_build", "_is_closed", "clients")

    def __init__(self, build: Callable[[K], T], *, is_closed: Callable[[T], bool]) -> None:
        self._build = build
        self._is_closed = is_closed
        self.clients: dict[K, T] = {}

    def get(self, key: K) -> T:
        client = self.clients.get(key)
        if client is None or self._is_closed(client):
            client = self.clients[key] = self._build(key)
        return client

    def drain(self) -> list[T]:
        clients = list(self.clients.values())
        self.clients.clear()
        return clients
