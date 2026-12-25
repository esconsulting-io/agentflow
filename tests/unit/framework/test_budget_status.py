from datetime import date, datetime, timezone
from decimal import Decimal
import uuid

import pytest

from agentflow_core.budget import status as budget_status
from agentflow_core.budget.active_policy import ActiveBudgetPolicy
from agentflow_core.budget.funder_authority import AuthorityUnavailable, FunderFence, FunderState
from agentflow_core.budget.funder_runtime import AuthorityInitializing, AuthorityNotEnrolled
from agentflow_core.budget.identity import TenantShardIdentity
from agentflow_core.budget.policy import BudgetPolicyDocument
from agentflow_core.budget.policy_store import budget_policy_digest
from agentflow_core.budget.providers import tenant_budget_context
from agentflow_core.plugins.contracts import ScopeRef

_NOW = datetime(2026, 8, 17, tzinfo=timezone.utc)


def _active(cap: str = "100") -> ActiveBudgetPolicy:
    document = BudgetPolicyDocument(monthly_cap_usd=cap)
    return ActiveBudgetPolicy(
        policy_id="default",
        version=1,
        lock_version=1,
        digest=budget_policy_digest(document),
        document=document,
    )


def _fence(cap: str = "100") -> FunderFence:
    return FunderFence(
        shard=TenantShardIdentity.from_tenant_database(environment="test", tenant_database="tenant_a"),
        subject_key="a" * 64,
        period_start=date(2026, 8, 1),
        generation=uuid.UUID(int=1),
        policy_digest="b" * 64,
        cap_usd=Decimal(cap),
    )


class _Authority:
    def __init__(self, *, settled: str, reserved: str = "0") -> None:
        self.settled = Decimal(settled)
        self.reserved = Decimal(reserved)
        self.reads: list[FunderFence] = []

    async def read(self, fence: FunderFence) -> FunderState:
        self.reads.append(fence)
        return FunderState(fence, self.settled, self.reserved, 0)


def _patch_sql(monkeypatch: pytest.MonkeyPatch, *, cap: str = "100", fence: object) -> None:
    async def active_policy(_session, *, policy_id: str):
        assert policy_id == "default"
        return _active(cap)

    async def load_fence(_session, *, context, instant):
        assert context == tenant_budget_context("tenant-a")
        assert instant == _NOW
        if isinstance(fence, Exception):
            raise fence
        return fence

    monkeypatch.setattr(budget_status, "get_active_budget_policy_in_session", active_policy)
    monkeypatch.setattr(budget_status, "load_runtime_fence_in_session", load_fence)


@pytest.mark.parametrize(
    ("settled", "reserved", "expected"),
    [
        ("0", "0", "allowed"),
        ("79.99", "0", "allowed"),
        ("70", "10", "near_exhaustion"),
        ("100", "0", "denied"),
        ("90", "15", "denied"),
    ],
)
async def test_context_budget_status_reads_the_enforced_funder_authority(
    monkeypatch: pytest.MonkeyPatch, settled: str, reserved: str, expected: str
) -> None:
    _patch_sql(monkeypatch, fence=_fence())
    inputs = await budget_status.load_budget_status_inputs_in_session(
        object(), budget_context=tenant_budget_context("tenant-a"), now=_NOW
    )
    authority = _Authority(settled=settled, reserved=reserved)
    result = await budget_status.read_context_budget_status(inputs, authority=authority)
    assert authority.reads == [_fence()]
    assert result.state == expected
    assert result.category == "monthly_llm_budget"
    assert result.period_start == "2026-08-01"
    assert (result.settled_usd, result.reserved_usd) == (Decimal(settled), Decimal(reserved))


@pytest.mark.parametrize("missing", [AuthorityNotEnrolled("none"), AuthorityInitializing("pending")])
async def test_unenrolled_month_reports_zero_spend_without_a_redis_read(
    monkeypatch: pytest.MonkeyPatch, missing: Exception
) -> None:
    _patch_sql(monkeypatch, fence=missing)
    inputs = await budget_status.load_budget_status_inputs_in_session(
        object(), budget_context=tenant_budget_context("tenant-a"), now=_NOW
    )
    assert inputs.fence is None
    authority = _Authority(settled="999")
    result = await budget_status.read_context_budget_status(inputs, authority=authority)
    assert authority.reads == []
    assert result.state == "allowed"
    assert result.settled_usd == Decimal("0")


async def test_unavailable_authority_and_unsynchronized_cap_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_sql(monkeypatch, fence=AuthorityUnavailable("recovering"))
    with pytest.raises(AuthorityUnavailable, match="recovering"):
        await budget_status.load_budget_status_inputs_in_session(
            object(), budget_context=tenant_budget_context("tenant-a"), now=_NOW
        )

    _patch_sql(monkeypatch, cap="100", fence=_fence(cap="50"))
    with pytest.raises(AuthorityUnavailable, match="synchronization"):
        await budget_status.load_budget_status_inputs_in_session(
            object(), budget_context=tenant_budget_context("tenant-a"), now=_NOW
        )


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

    async def load_fence(_session, **_kwargs):
        return _fence(cap="25")

    monkeypatch.setattr(budget_status, "get_active_budget_policy_in_session", active_policy)
    monkeypatch.setattr(budget_status, "load_runtime_fence_in_session", load_fence)
    inputs = await budget_status.load_budget_status_inputs_in_session(object(), budget_context=context, now=_NOW)
    result = await budget_status.read_context_budget_status(inputs, authority=_Authority(settled="20"))
    assert result.state == "near_exhaustion"
    assert result.effective_cap_usd == Decimal("25.00000000")
    assert result.effective_source["kind"] == "scoped_override"


def test_zero_cap_is_denied() -> None:
    assert budget_status.budget_runtime_state(authorized=Decimal("0"), cap=Decimal("0")) == "denied"


async def test_context_budget_status_rejects_naive_clock() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        await budget_status.load_budget_status_inputs_in_session(
            object(), budget_context=tenant_budget_context("tenant-a"), now=datetime(2026, 8, 17)
        )
