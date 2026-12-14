"""Protect current and historical platform attribution names from agent collisions.

``Maintenance`` remains reserved because deployed usage rows keep that name
after the workload feature is reverted.
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from framework.bootstrap.tenant_bootstrap import _report_reserved_attribution_name_collisions
from framework.database._agent_catalog_mixin import _AgentCatalogMixin
from framework.database.migration_models import Agent
from framework.models.agent_models import AgentConfig
from framework.observability.usage_context import (
    LEGACY_MAINTENANCE_USAGE_AGENT_NAME,
    RESERVED_USAGE_AGENT_NAMES,
    SYSTEM_USAGE_AGENT_NAME,
)
from framework.services.agent_catalog_store import AgentCatalogStore


class _RecordingSession:
    """Async-context session that records whether any row was staged/committed."""

    def __init__(self, existing: Agent | None = None) -> None:
        self.added: list[object] = []
        self.committed = False
        self.existing = existing
        self.lock_keys: list[str] = []

    async def __aenter__(self) -> _RecordingSession:
        return self

    async def __aexit__(self, *_exc) -> bool:
        return False

    def add(self, obj: object) -> None:
        self.added.append(obj)

    async def get(self, _model, _agent_id: str, *, with_for_update=False, populate_existing=False) -> Agent | None:
        return self.existing

    async def execute(self, stmt, params=None):
        # The only statement allowed before the name check is the agent's row advisory lock.
        if "pg_advisory_xact_lock" in str(stmt):
            self.lock_keys.extend(params["lock_keys"])
            return None
        raise AssertionError("reserved names must be rejected before querying")

    async def commit(self) -> None:
        self.committed = True

    def begin(self) -> _RecordingTransaction:
        return _RecordingTransaction(self)


class _RecordingTransaction:
    """Commit the recording session when the transaction block exits cleanly."""

    def __init__(self, session: _RecordingSession) -> None:
        self.session = session

    async def __aenter__(self) -> _RecordingTransaction:
        return self

    async def __aexit__(self, exc_type, *_exc) -> bool:
        if exc_type is None:
            await self.session.commit()
        return False


class _Catalog(_AgentCatalogMixin):
    def __init__(self, existing: Agent | None = None) -> None:
        self.session = _RecordingSession(existing)

    def async_session_factory(self) -> _RecordingSession:
        return self.session


def _config(name: str) -> AgentConfig:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    return AgentConfig(
        id="00000000-0000-4000-8000-000000000abc",
        name=name,
        display_name=name,
        description="probe",
        icon="group",
        is_system_agent=False,
        sub_agent_count=0,
        created_at=now,
        updated_at=now,
        is_active=True,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reserved",
    ["System", "system", "SYSTEM", "sYsTeM", "Maintenance", "maintenance", "MAINTENANCE"],
)
async def test_create_agent_rejects_reserved_usage_name(reserved):
    """A tenant cannot create an agent named ``System`` in any casing, and no
    row is staged or committed when the name is rejected."""
    catalog = _Catalog()
    with pytest.raises(ValueError, match="reserved"):
        await AgentCatalogStore(catalog).create_agent(_config(reserved))
    assert catalog.session.added == []
    assert catalog.session.lock_keys == []
    assert catalog.session.committed is False


@pytest.mark.asyncio
async def test_reserved_names_match_usage_buckets():
    """Pin the guard to the rollup's reserved bucket name so the two can't drift
    apart (the guard exists precisely to protect that bucket)."""
    assert SYSTEM_USAGE_AGENT_NAME == "System"
    assert LEGACY_MAINTENANCE_USAGE_AGENT_NAME == "Maintenance"
    assert {"System", "Maintenance"} == RESERVED_USAGE_AGENT_NAMES


@pytest.mark.asyncio
@pytest.mark.parametrize("reserved", ["System", "system", "Maintenance", "maintenance"])
async def test_update_agent_rejects_renaming_to_reserved_usage_name(reserved):
    """Renaming cannot bypass the reservation enforced during creation."""
    existing = Agent(id="00000000-0000-4000-8000-000000000abc", name="Helper")
    catalog = _Catalog(existing)

    with pytest.raises(ValueError, match="reserved"):
        await AgentCatalogStore(catalog).update_agent(existing.id, {"name": reserved})

    assert catalog.session.committed is False


class _CollisionSession:
    def __init__(self, rows: list[SimpleNamespace]) -> None:
        self.rows = rows
        self.statements: list[str] = []
        self.params: dict[str, object] = {}
        self.committed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc) -> bool:
        return False

    async def execute(self, statement, params):
        self.statements.append(" ".join(str(statement).split()))
        self.params = params
        return SimpleNamespace(all=lambda: self.rows)

    async def commit(self) -> None:
        self.committed = True


class _CollisionDb:
    def __init__(self, rows: list[SimpleNamespace]) -> None:
        self.session = _CollisionSession(rows)

    def async_session_factory(self) -> _CollisionSession:
        return self.session


@pytest.mark.asyncio
async def test_bootstrap_reports_existing_legacy_maintenance_name(monkeypatch):
    row = SimpleNamespace(id="agent-a", name="maintenance", is_active=True)
    db = _CollisionDb([row])
    increment = Mock()
    monkeypatch.setattr("framework.bootstrap.tenant_bootstrap.safe_increment", increment)
    monkeypatch.setattr("framework.bootstrap.tenant_bootstrap.logger.warning", lambda *_args, **_kwargs: None)

    assert await _report_reserved_attribution_name_collisions(db, "tenant-a") == 1
    assert db.session.params == {"reserved_lookup_keys": ["maintenance", "system"]}
    assert db.session.statements == [
        "SELECT id, name, archived_at IS NULL AS is_active FROM agents "
        "WHERE lower(name) = ANY(:reserved_lookup_keys) ORDER BY name"
    ]
    assert db.session.committed is False
    increment.assert_called_once_with(
        "usage_attribution.reserved_name_collision",
        tags=["tenant:tenant-a", "reserved_name:Maintenance"],
    )


@pytest.mark.asyncio
async def test_bootstrap_is_silent_without_reserved_name_collisions(monkeypatch):
    db = _CollisionDb([])
    increment = Mock()
    warning = Mock()
    monkeypatch.setattr("framework.bootstrap.tenant_bootstrap.safe_increment", increment)
    monkeypatch.setattr("framework.bootstrap.tenant_bootstrap.logger.warning", warning)

    assert await _report_reserved_attribution_name_collisions(db, "tenant-a") == 0
    assert db.session.committed is False
    increment.assert_not_called()
    warning.assert_not_called()
