from datetime import datetime, timezone
from decimal import Decimal

import pytest

from framework.budget import status as budget_status
from framework.budget.policy import BudgetPolicyDocument
from framework.budget.policy_store import ActiveBudgetPolicy, budget_policy_digest
from framework.budget.providers import tenant_budget_context
from framework.budget.reporting import BudgetCounterStatus
from framework.plugins.contracts import ScopeRef


def _active(cap: str = "100") -> ActiveBudgetPolicy:
    document = BudgetPolicyDocument(monthly_cap_usd=cap)
    return ActiveBudgetPolicy(
        policy_id="default",
        version=1,
        lock_version=1,
        digest=budget_policy_digest(document),
        document=document,
    )


def _counter(*, kind: str = "primary", cap: str = "100", authorized: str = "0", over: bool = False):
    return BudgetCounterStatus(
        counter_key=kind[0] * 64,
        counter_kind=kind,
        monthly_cap_usd=Decimal(cap),
        committed_cost_usd=Decimal(authorized),
        unsettled_reserved_usd=Decimal("0"),
        outstanding_granted_usd=Decimal("0"),
        retained_recovery_usd=Decimal("0"),
        request_count=3,
        over_limit=over,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("counters", "expected"),
    [
        ((), "allowed"),
        ((_counter(authorized="79.99"),), "allowed"),
        ((_counter(authorized="80"),), "near_exhaustion"),
        ((_counter(authorized="100"),), "denied"),
        ((_counter(kind="team", cap="10", authorized="9"),), "near_exhaustion"),
        ((_counter(kind="user", cap="10", authorized="2", over=True),), "denied"),
    ],
)
async def test_context_budget_status_uses_balance_projection_and_worst_counter(
    monkeypatch: pytest.MonkeyPatch,
    counters: tuple[BudgetCounterStatus, ...],
    expected: str,
) -> None:
    async def active_policy(_session, *, policy_id: str):
        assert policy_id == "default"
        return _active()

    async def load_counters(_session, *, period_start, budget_context):
        assert period_start.isoformat() == "2026-08-01"
        assert budget_context == tenant_budget_context("tenant-a")
        return counters

    monkeypatch.setattr(budget_status, "get_active_budget_policy_in_session", active_policy)
    monkeypatch.setattr(budget_status, "load_budget_counter_status_in_session", load_counters)
    result = await budget_status.load_context_budget_status_in_session(
        object(),
        budget_context=tenant_budget_context("tenant-a"),
        now=datetime(2026, 8, 17, tzinfo=timezone.utc),
    )
    assert result.state == expected
    assert result.category == "monthly_llm_budget"
    assert result.period_start == "2026-08-01"


@pytest.mark.asyncio
async def test_context_budget_status_uses_effective_override_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    scope = ScopeRef(provider="default", scope_type="tenant", scope_id="tenant-a")
    context = tenant_budget_context("tenant-a").model_copy(
        update={
            "allowance_override_usd": Decimal("25"),
            "allowance_override_scope": scope,
            "allowance_source_version": "override-v1",
        }
    )

    async def active_policy(_session, *, policy_id: str):  # noqa: ARG001
        return _active("100")

    async def load_counters(_session, **_kwargs):
        return (_counter(cap="25", authorized="20"),)

    monkeypatch.setattr(budget_status, "get_active_budget_policy_in_session", active_policy)
    monkeypatch.setattr(budget_status, "load_budget_counter_status_in_session", load_counters)
    result = await budget_status.load_context_budget_status_in_session(
        object(),
        budget_context=context,
        now=datetime(2026, 8, 17, tzinfo=timezone.utc),
    )
    assert result.state == "near_exhaustion"
    assert result.effective_cap_usd == Decimal("25.00000000")
    assert result.effective_source["kind"] == "scoped_override"


@pytest.mark.asyncio
async def test_context_budget_status_rejects_naive_clock() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        await budget_status.load_context_budget_status_in_session(
            object(), budget_context=tenant_budget_context("tenant-a"), now=datetime(2026, 8, 17)
        )
