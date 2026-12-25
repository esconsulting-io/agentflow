from __future__ import annotations

from dataclasses import dataclass

from agentflow_core.utils.client_registry import ClientRegistry


@dataclass
class _Client:
    key: str
    closed: bool = False


def test_reuses_an_open_client_and_rebuilds_a_closed_one():
    registry = ClientRegistry(_Client, is_closed=lambda client: client.closed)
    first = registry.get("a")
    assert registry.get("a") is first
    assert registry.get("b") is not first
    first.closed = True
    assert registry.get("a") is not first


def test_drain_returns_every_client_and_forgets_them():
    registry = ClientRegistry(_Client, is_closed=lambda client: client.closed)
    clients = {registry.get("a").key, registry.get("b").key}
    assert {client.key for client in registry.drain()} == clients
    assert registry.drain() == []
