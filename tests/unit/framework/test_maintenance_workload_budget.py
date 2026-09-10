"""The maintenance workload budget: it binds background spend, and only that.

Three contracts matter here and nothing else does. First, the gate refuses once
a tenant's recorded maintenance spend reaches its configured monthly cap, and
refuses rather than guesses when it cannot establish either figure — an
admission gate that admitted on an unreadable basis would be the ES-289 failure
again with a cap-shaped comment on it. Second, the cap it enforces is expressed
over the ``workload`` dimension, which interactive chat never carries, so no
configuration of this budget can deny a user's turn. Third, the basis it
compares against is exactly the platform's own rows: a tenant agent that happens
to share the reserved attribution name must not spend the tenant's maintenance
budget for it.
"""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from framework.budget.maintenance_workload import (
    MAINTENANCE_WORKLOAD,
    MaintenanceWorkloadBudgetExhausted,
    MaintenanceWorkloadBudgetUnavailable,
    MaintenanceWorkloadNotAdmitted,
    admit_maintenance_workload_spend,
)

pytestmark = pytest.mark.unit

TENANT = "tenant-1"


@pytest.mark.parametrize("outcome", ["budget_exhausted", "budget_unavailable"])
def test_budget_deferrals_do_not_consume_the_no_progress_retry_bound(outcome: str) -> None:
    from framework.memory.maintenance_progress import _no_progress_params

    assert _no_progress_params(outcome=outcome, advanced=False)["benign"] is True


def test_workload_spend_index_is_part_of_canonical_schema_metadata() -> None:
    from framework.database.migration_models import LLMUsageEvent

    index = next(
        item for item in LLMUsageEvent.__table__.indexes if item.name == "llm_usage_events_named_workload_month_idx"
    )
    assert [str(expression) for expression in index.expressions] == [
        "llm_usage_events.tenant_name",
        "llm_usage_events.agent_name",
        "llm_usage_events.created_at DESC",
    ]
    assert str(index.dialect_options["postgresql"]["where"]) == "agent_name IS NOT NULL AND agent_id IS NULL"


def test_maintenance_usage_context_cannot_override_platform_attribution_with_an_agent_id() -> None:
    from framework.memory.maintenance_progress import maintenance_usage_context

    with pytest.raises(TypeError, match="agent_id"):
        maintenance_usage_context(agent_id="agent-that-would-escape-the-cap")


def _patch_basis(monkeypatch, *, cap: str | Exception, recorded: str | Exception) -> None:
    """Bind the gate's two inputs: the configured cap and recorded spend."""

    async def _cap():
        if isinstance(cap, Exception):
            raise cap
        return Decimal(cap)

    async def _recorded(tenant_id, *, now=None):  # noqa: ARG001
        if isinstance(recorded, Exception):
            raise recorded
        return Decimal(recorded)

    monkeypatch.setattr("framework.services.tenant_config_service.get_maintenance_monthly_cap", _cap)
    monkeypatch.setattr("framework.budget.maintenance_workload.recorded_maintenance_month_spend", _recorded)


@pytest.mark.asyncio
async def test_admits_while_recorded_spend_is_below_the_cap(monkeypatch) -> None:
    """Ordinary maintenance is admitted; the gate is a cap, not an off switch."""
    _patch_basis(monkeypatch, cap="25.00", recorded="24.99999999")
    assert await admit_maintenance_workload_spend(TENANT) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cap", "recorded"),
    [
        ("25.00", "25.00"),  # exactly at the cap admits nothing further
        ("25.00", "25.00000001"),  # already over
        ("0", "0"),  # a configured zero cap stops maintenance outright
    ],
)
async def test_refuses_once_recorded_spend_reaches_the_cap(monkeypatch, cap: str, recorded: str) -> None:
    """Fails when the comparison admits at the boundary or treats a 0 cap as unset.

    A ``>`` comparison would let every tenant spend one more maintenance review
    past its cap forever, and reading 0 as "unset" would silently ignore the one
    setting an operator reaches for to stop a leak.
    """
    _patch_basis(monkeypatch, cap=cap, recorded=recorded)

    with pytest.raises(MaintenanceWorkloadBudgetExhausted) as raised:
        await admit_maintenance_workload_spend(TENANT)

    assert raised.value.tenant_id == TENANT
    assert raised.value.monthly_cap_usd == Decimal(cap)
    assert raised.value.recorded_spend_usd == Decimal(recorded)
    assert raised.value.maintenance_outcome == "budget_exhausted"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cap", "recorded"),
    [
        (RuntimeError("tenant config unavailable"), "0"),
        ("25.00", RuntimeError("ledger unavailable")),
        ("-1", "0"),  # a malformed configured cap is rejected, not coerced
    ],
)
async def test_fails_closed_when_the_basis_cannot_be_established(monkeypatch, cap, recorded) -> None:
    """Fails when an unreadable or invalid basis admits spend anyway.

    Pausing an unmeasurable workload costs a tenant a deferred memory; admitting
    it costs money nobody can account for. The distinct exception keeps "over
    budget" and "cannot tell" apart for the operator, while both pause.
    """
    _patch_basis(monkeypatch, cap=cap, recorded=recorded)

    with pytest.raises(MaintenanceWorkloadBudgetUnavailable) as raised:
        await admit_maintenance_workload_spend(TENANT)

    assert raised.value.tenant_id == TENANT
    assert raised.value.maintenance_outcome == "budget_unavailable"
    # Callers pause on the shared base, so both reasons must reach one handler.
    assert isinstance(raised.value, MaintenanceWorkloadNotAdmitted)


def test_workload_is_not_exposed_as_a_public_budget_policy_counter_kind() -> None:
    """The dedicated maintenance cap must not widen the administrator API enum."""
    from framework.budget.policy import BudgetCounterRule

    with pytest.raises(ValueError, match="counter_kind"):
        BudgetCounterRule(
            counter_kind="workload",
            selector={"workload": MAINTENANCE_WORKLOAD},
            monthly_cap_usd=Decimal("25"),
        )


@pytest.mark.asyncio
async def test_recorded_spend_reads_the_reserved_attribution_name_in_the_tenant_s_database() -> None:
    """The spend basis is this tenant's maintenance rows, not another tenant's.

    Sleep-time runs off-request, where the tool-context tenant and the
    database-connection tenant are set by different callers and can diverge.
    Fails if the ledger read is not scoped to the tenant whose cap is being
    enforced, or if it stops filtering on the reserved attribution name — either
    would enforce a cap against the wrong spend.
    """
    from unittest.mock import patch

    from framework.budget import maintenance_workload
    from framework.observability.usage_context import MAINTENANCE_USAGE_AGENT_NAME

    observed: dict[str, object] = {}
    scopes: list[str] = []

    async def _read(_session, *, tenant_name, month_start, attribution_name):
        observed.update(
            tenant_name=tenant_name,
            attribution_name=attribution_name,
            month_start=month_start,
            scoped_to=list(scopes),
        )
        return Decimal("3.5")

    class _Scope:
        def __init__(self, tenant: str) -> None:
            self._tenant = tenant

        async def __aenter__(self):
            scopes.append(self._tenant)
            return None

        async def __aexit__(self, *_exc) -> bool:
            return False

    class _Session:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *_exc) -> bool:
            return False

    with (
        patch("framework.billing.monthly_spend.recorded_workload_month_spend", new=_read),
        patch("framework.database.connection.get_current_tenant", return_value="a-different-tenant"),
        patch("framework.database.connection.tenant_context", new=_Scope),
        patch(
            "framework.database.connection.get_database",
            new=AsyncMock(return_value=type("_Db", (), {"async_session_factory": staticmethod(_Session)})()),
        ),
    ):
        spend = await maintenance_workload.recorded_maintenance_month_spend(TENANT)

    assert spend == Decimal("3.5")
    assert observed["tenant_name"] == TENANT
    assert observed["attribution_name"] == MAINTENANCE_USAGE_AGENT_NAME
    # The read happened inside an explicit scope for this tenant's database.
    assert observed["scoped_to"] == [TENANT]
    assert observed["month_start"].day == 1
    assert observed["month_start"].utcoffset().total_seconds() == 0


def test_the_cap_basis_counts_only_platform_attributed_rows() -> None:
    """The cap basis must exclude a tenant agent that shares the reserved name.

    Fails when the basis identifies platform spend by attribution name alone. A
    tenant may already hold an agent named ``Maintenance`` -- the catalog guard
    refuses the name on create and rename but cannot reach a row that predates
    the reservation, and ``_validate_agent_name`` imposes no charset that would
    let the platform pick a collision-proof label. That agent's ordinary chat
    rows carry the same ``agent_name``, so without ``agent_id IS NULL`` its
    user-facing spend is summed into the maintenance cap basis and pauses the
    tenant's background maintenance for the rest of the month.

    ``agent_id`` is the discriminator that cannot collide: platform attribution
    clears it (``maintenance_usage_attribution``, and ``_resolve_usage_agent_id``
    returning ``None`` for a name-attributed row), while a row produced by an
    agent always carries the id it ran under.

    A LATERAL join is PostgreSQL-only and neither SQLite nor sqlglot's executor
    can run this statement, so the seam at unit level is the statement itself.
    The WHERE clause is compared as a parsed conjunct set rather than as text,
    so reformatting the query is free and dropping or weakening a predicate is
    not.
    """
    import sqlglot

    from framework.billing.monthly_spend import _WORKLOAD_MONTH_SPEND_SQL

    where = sqlglot.parse_one(str(_WORKLOAD_MONTH_SPEND_SQL), dialect="postgres").args["where"]

    assert {conjunct.sql(dialect="postgres") for conjunct in where.this.flatten()} == {
        "event.tenant_name = %(tenant)s",
        "event.agent_name = %(attribution_name)s",
        "event.agent_id IS NULL",
        "event.created_at >= %(month_since)s",
    }


@pytest.mark.asyncio
async def test_the_cap_is_read_in_the_database_of_the_tenant_being_enforced(monkeypatch) -> None:
    """The cap and the spend it is compared against come from one tenant's database.

    The cap read resolves its short-TTL cache key and its ``tenant_config`` row
    from the ambient tenant, while the spend basis is scoped explicitly to the
    tenant being enforced. Fails if the cap is read outside that same scope: an
    off-request caller whose ambient tenant differs from ``tenant_id`` — a
    worker, a batch reconciler, an admin-triggered run — would then enforce one
    tenant's configured cap against another tenant's recorded spend.
    """
    from framework.database.connection import get_current_tenant, tenant_context

    cap_read_in: list[str | None] = []

    async def _cap():
        cap_read_in.append(get_current_tenant())
        return Decimal("25.00")

    async def _recorded(tenant_id, *, now=None):  # noqa: ARG001
        return Decimal("0")

    monkeypatch.setattr("framework.services.tenant_config_service.get_maintenance_monthly_cap", _cap)
    monkeypatch.setattr("framework.budget.maintenance_workload.recorded_maintenance_month_spend", _recorded)

    async with tenant_context("a-different-tenant"):
        assert await admit_maintenance_workload_spend(TENANT) is None
        # The explicit scope is a pin, not a takeover: the caller's tenant survives it.
        assert get_current_tenant() == "a-different-tenant"

    assert cap_read_in == [TENANT]
