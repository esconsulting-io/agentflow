"""The by-agent usage rollup reserves names for platform work: ``System`` for
background platform LLM work and ``Maintenance`` for sleep-time conversation
maintenance. Nothing in the schema enforces those reservations, so the
name-mutating catalog paths must reject them (case-insensitively) — otherwise a
tenant agent would absorb platform cost into its own bar through the rollup's
case-insensitive name join, and for ``Maintenance`` would also corrupt the spend
basis the maintenance workload budget enforces against.

The guard lives in ``_assert_agent_name_available``, which every create and
rename path already calls, so creating and renaming are both covered.

It cannot cover the tenant that already held such an agent before the name was
reserved, and ``Maintenance`` is an entirely plausible name for a customer's own
agent. That case is detected, not repaired: tenant bootstrap reports it once per
process per tenant so the merged reporting bar is visible to an operator instead
of silent. The cap basis is exact regardless (see
``framework.billing.monthly_spend``), so the residual harm is cosmetic and the
repair — a rename — belongs to the tenant.
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from framework.bootstrap.tenant_bootstrap import _report_reserved_attribution_name_collisions
from framework.database._agent_catalog_mixin import _AgentCatalogMixin
from framework.database.migration_models import Agent
from framework.models.agent_models import AgentConfig
from framework.observability.usage_context import (
    MAINTENANCE_USAGE_AGENT_NAME,
    RESERVED_USAGE_AGENT_NAMES,
    SYSTEM_USAGE_AGENT_NAME,
)

pytestmark = pytest.mark.unit


class _RecordingSession:
    """Async-context session that records whether any row was staged/committed."""

    def __init__(self, existing: Agent | None = None) -> None:
        self.added: list[object] = []
        self.committed = False
        self._existing = existing

    async def get(self, _model: object, _identity: str) -> Agent | None:
        return self._existing

    async def execute(self, *_args, **_kwargs):
        raise AssertionError("A rejected reserved name must not reach a uniqueness query")

    async def __aenter__(self) -> _RecordingSession:
        return self

    async def __aexit__(self, *_exc) -> bool:
        return False

    def add(self, obj: object) -> None:
        self.added.append(obj)

    async def commit(self) -> None:
        self.committed = True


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
    ["System", "system", "SYSTEM", "sYsTeM", "Maintenance", "maintenance", "MAINTENANCE", "mAiNtEnAnCe"],
)
async def test_create_agent_rejects_reserved_name(reserved):
    """A tenant cannot create an agent under a reserved name in any casing, and
    no row is staged or committed when the name is rejected."""
    catalog = _Catalog()
    with pytest.raises(ValueError, match="reserved"):
        await catalog.create_agent(_config(reserved))
    assert catalog.session.added == []
    assert catalog.session.committed is False


@pytest.mark.asyncio
@pytest.mark.parametrize("reserved", [SYSTEM_USAGE_AGENT_NAME, MAINTENANCE_USAGE_AGENT_NAME, "maintenance"])
async def test_update_agent_rejects_renaming_onto_a_reserved_name(monkeypatch, reserved):
    """Renaming an existing agent onto a reserved name is refused too.

    Fails when only creation is guarded: a tenant could then create ``Helper``
    and rename it to ``Maintenance``, capturing the platform bucket through the
    rollup's case-insensitive name join — the same capture creation refuses, one
    request later. Nothing is committed.
    """
    monkeypatch.setattr("framework.database._agent_catalog_mixin.acquire_locks", AsyncMock())
    catalog = _Catalog(existing=Agent(id="00000000-0000-4000-8000-000000000abc", name="Helper"))

    with pytest.raises(ValueError, match="reserved"):
        await catalog.update_agent("00000000-0000-4000-8000-000000000abc", {"name": reserved})
    assert catalog.session.committed is False


def test_reserved_names_match_the_usage_buckets_they_protect():
    """Pin the guard to the rollup's reserved bucket names so the two can't
    drift apart (the guard exists precisely to protect those buckets)."""
    assert SYSTEM_USAGE_AGENT_NAME == "System"
    assert MAINTENANCE_USAGE_AGENT_NAME == "Maintenance"
    assert {"System", "Maintenance"} == RESERVED_USAGE_AGENT_NAMES


class _CollisionProbeSession:
    """Session that answers the collision probe and refuses to be written through."""

    def __init__(self, rows: list[SimpleNamespace]) -> None:
        self._rows = rows
        self.statements: list[str] = []
        self.params: list[dict[str, object]] = []
        self.committed = False

    async def execute(self, statement, params=None):
        self.statements.append(" ".join(str(statement).split()))
        self.params.append(params or {})
        return SimpleNamespace(all=lambda: self._rows)

    async def commit(self) -> None:
        self.committed = True

    async def __aenter__(self) -> _CollisionProbeSession:
        return self

    async def __aexit__(self, *_exc) -> bool:
        return False


class _CollisionProbeDb:
    def __init__(self, rows: list[SimpleNamespace]) -> None:
        self.session = _CollisionProbeSession(rows)

    def async_session_factory(self) -> _CollisionProbeSession:
        return self.session


def _agent_row(agent_id: str, name: str, *, is_active: bool = True) -> SimpleNamespace:
    return SimpleNamespace(id=agent_id, name=name, is_active=is_active)


@pytest.mark.asyncio
async def test_bootstrap_reports_an_agent_that_already_holds_a_reserved_name():
    """The half of the reservation the catalog guard cannot enforce is reported.

    Fails when a tenant that already had an agent named ``Maintenance`` (or
    ``System``) before the reservation existed produces no operator-visible
    signal. The rollup joins on ``lower(agents.name)``, so that tenant's bar
    silently absorbs the platform's rows; without this report the merge looks
    like the agent simply costing more. Casing must not hide it either — the
    join key is lowercased, so ``maintenance`` collides exactly as
    ``Maintenance`` does.
    """
    db = _CollisionProbeDb([_agent_row("agent-a", "maintenance"), _agent_row("agent-b", "System")])
    increments: list[tuple[str, list[str]]] = []

    with (
        patch("framework.bootstrap.tenant_bootstrap.logger") as log,
        patch(
            "framework.bootstrap.tenant_bootstrap.safe_increment",
            side_effect=lambda metric, tags=None: increments.append((metric, tags or [])),
        ),
        patch("framework.database.connection.get_current_tenant", return_value="tenant-a"),
    ):
        collisions = await _report_reserved_attribution_name_collisions(db)

    assert collisions == 2

    reported = [call.kwargs["data"] for call in log.warning.call_args_list]
    assert [call.kwargs["event"] for call in log.warning.call_args_list] == [
        "usage_attribution.reserved_name_collision",
        "usage_attribution.reserved_name_collision",
    ]
    # The stored name is reported as stored; the bucket it collides with is
    # reported in its canonical casing, which is what an operator searches for.
    assert [(entry["agent_id"], entry["agent_name"], entry["reserved_name"]) for entry in reported] == [
        ("agent-a", "maintenance", MAINTENANCE_USAGE_AGENT_NAME),
        ("agent-b", "System", SYSTEM_USAGE_AGENT_NAME),
    ]
    assert {entry["tenant"] for entry in reported} == {"tenant-a"}
    assert increments == [
        (
            "usage_attribution.reserved_name_collision",
            ["tenant:tenant-a", f"reserved_name:{MAINTENANCE_USAGE_AGENT_NAME}"],
        ),
        ("usage_attribution.reserved_name_collision", ["tenant:tenant-a", f"reserved_name:{SYSTEM_USAGE_AGENT_NAME}"]),
    ]


@pytest.mark.asyncio
async def test_the_collision_report_never_touches_the_tenant_s_agents():
    """Detection only: a customer's agent is their data, not ours to repair.

    Fails if the check ever grows a rename, a deactivation, or any other write.
    Renaming an agent out from under a tenant would break every integration
    that addresses it by name, to fix a reporting bar.
    """
    db = _CollisionProbeDb([_agent_row("agent-a", "Maintenance")])

    with (
        patch("framework.bootstrap.tenant_bootstrap.logger"),
        patch("framework.bootstrap.tenant_bootstrap.safe_increment"),
        patch("framework.database.connection.get_current_tenant", return_value="tenant-a"),
    ):
        await _report_reserved_attribution_name_collisions(db)

    assert db.session.statements == [
        "SELECT id, name, is_active FROM agents WHERE lower(name) = ANY(:reserved_lookup_keys) ORDER BY name"
    ]
    assert db.session.params == [{"reserved_lookup_keys": ["maintenance", "system"]}]
    assert db.session.committed is False


@pytest.mark.asyncio
async def test_a_tenant_without_a_collision_is_silent():
    """No collision must produce no signal at all.

    Fails if the check reports unconditionally: an alert that fires for every
    tenant on every process start is one an operator learns to ignore, which is
    the same as not reporting the real collision.
    """
    db = _CollisionProbeDb([])

    with (
        patch("framework.bootstrap.tenant_bootstrap.logger") as log,
        patch("framework.bootstrap.tenant_bootstrap.safe_increment") as increment,
        patch("framework.database.connection.get_current_tenant", return_value="tenant-a"),
    ):
        assert await _report_reserved_attribution_name_collisions(db) == 0

    assert log.warning.call_args_list == []
    assert increment.call_args_list == []
