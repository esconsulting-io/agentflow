"""Offline contract tests for the sleep-time pending-work query.

Real PostgreSQL selection semantics (enrollment boundary, claim skipping,
fairness rotation) are proved in ``tests/integration/test_maintenance_progress.py``.
These tests own the input boundary contract, the row-mapping shape the scheduler
consumes, and the statement-count invariant that keeps a recovery tick bounded as
a tenant's conversation count grows.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
import re
from typing import Any

import pytest

from framework.memory import maintenance_progress
from framework.memory.maintenance_progress import PendingMaintenance, select_pending_maintenance

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_scoped_maintenance_follows_the_session_atomic_activation(monkeypatch):
    monkeypatch.setattr(maintenance_progress.settings, "RUNTIME_SCOPE_PARTITIONING_ENABLED", False)
    assert maintenance_progress.scoped_maintenance_enabled() is False

    monkeypatch.setattr(maintenance_progress.settings, "RUNTIME_SCOPE_PARTITIONING_ENABLED", True)
    assert maintenance_progress.scoped_maintenance_enabled() is True


class _Result:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def mappings(self) -> _Result:
        return self

    def all(self) -> list[dict[str, Any]]:
        return self._rows


class _Session:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows
        self.statements: list[tuple[str, dict[str, Any]]] = []

    async def execute(self, statement, params=None):  # noqa: ANN001, ANN202
        self.statements.append((str(statement), params))
        return _Result(self._rows)


def _install(monkeypatch, rows: list[dict[str, Any]]) -> _Session:
    session = _Session(rows)

    @asynccontextmanager
    async def fake_get_async_session():  # noqa: ANN202
        yield session

    monkeypatch.setattr(maintenance_progress, "get_async_session", fake_get_async_session)
    return session


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("delay", "limit", "message"),
    [
        (-1, 10, "settle_delay_seconds must be a non-negative integer"),
        (True, 10, "settle_delay_seconds must be a non-negative integer"),
        (30.0, 10, "settle_delay_seconds must be a non-negative integer"),
        (30, 0, "limit must be a positive integer"),
        (30, -5, "limit must be a positive integer"),
        (30, True, "limit must be a positive integer"),
        (30, "100", "limit must be a positive integer"),
    ],
)
async def test_pending_selection_rejects_a_malformed_window_instead_of_coercing_it(monkeypatch, delay, limit, message):
    """Fails when a malformed settle window or cap reaches the database as a coerced value."""
    session = _install(monkeypatch, [])
    with pytest.raises(ValueError, match=re.escape(message)):
        await select_pending_maintenance(settle_delay_seconds=delay, limit=limit)
    assert session.statements == []


@pytest.mark.asyncio
async def test_pending_selection_accepts_integer_subclasses_used_by_config_wrappers(monkeypatch):
    class WrappedInteger(int):
        pass

    session = _install(monkeypatch, [])
    assert await select_pending_maintenance(settle_delay_seconds=WrappedInteger(30), limit=WrappedInteger(100)) == []
    assert len(session.statements) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("pending_count", [0, 1, 250])
async def test_pending_selection_costs_one_statement_regardless_of_how_much_work_is_pending(monkeypatch, pending_count):
    """Fails when selection reintroduces per-conversation I/O, so a tick's cost grows with the tenant."""
    rows = [
        {
            "conversation_id": f"conversation-{index}",
            "owner_user_id": f"user-{index}",
            "agent_id": None,
            "runtime_scope_snapshot": None,
        }
        for index in range(pending_count)
    ]
    session = _install(monkeypatch, rows)

    pending = await select_pending_maintenance(settle_delay_seconds=30, limit=100)

    assert len(session.statements) == 1
    assert session.statements[0][1] == {
        "delay": 30,
        "limit": 100,
        "max_streak": maintenance_progress.MAX_NO_PROGRESS_STREAK,
        "scoped_maintenance_enabled": False,
    }
    assert "c.scope_partition_key IS NULL" in session.statements[0][0]
    assert "p.runtime_scope_snapshot->'runtime_scope_path' = '[]'::jsonb" in session.statements[0][0]
    assert "p.runtime_scope_snapshot_recorded IS TRUE" in session.statements[0][0]
    assert len(pending) == pending_count
    assert all(isinstance(item, PendingMaintenance) and item.agent_id is None for item in pending)


@pytest.mark.asyncio
async def test_pending_selection_returns_the_owner_and_agent_the_scheduler_needs(monkeypatch):
    """Fails when a scheduled conversation loses its owner or its agent attribution."""
    _install(
        monkeypatch,
        [
            {
                "conversation_id": "conversation-1",
                "owner_user_id": "user-1",
                "agent_id": "agent-1",
                "runtime_scope_snapshot": None,
            },
            {
                "conversation_id": "conversation-2",
                "owner_user_id": "user-2",
                "agent_id": None,
                "runtime_scope_snapshot": None,
            },
        ],
    )

    assert await select_pending_maintenance(settle_delay_seconds=30, limit=100) == [
        PendingMaintenance(conversation_id="conversation-1", user_id="user-1", agent_id="agent-1"),
        PendingMaintenance(conversation_id="conversation-2", user_id="user-2", agent_id=None),
    ]


@pytest.mark.asyncio
async def test_pending_selection_restores_the_persisted_runtime_scope_snapshot(monkeypatch):
    from framework.execution.runtime_scope_snapshot import RuntimeScopeSnapshot

    payload = {
        "runtime_provider": "bridge",
        "runtime_scope_path": [{"provider": "bridge", "scopeType": "account", "scopeId": "account-1"}],
        "runtime_effective_config": {"settings": {"model": {"selectedChatAgentId": "agent-1"}}},
        "runtime_context": {"provider": "bridge"},
    }
    _install(
        monkeypatch,
        [
            {
                "conversation_id": "conversation-1",
                "owner_user_id": "user-1",
                "agent_id": "agent-1",
                "runtime_scope_snapshot": payload,
            }
        ],
    )

    pending = await select_pending_maintenance(settle_delay_seconds=30, limit=10)

    assert pending == [
        PendingMaintenance(
            conversation_id="conversation-1",
            user_id="user-1",
            agent_id="agent-1",
            runtime_scope_snapshot=RuntimeScopeSnapshot.from_payload(payload),
        )
    ]
