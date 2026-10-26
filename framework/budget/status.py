"""Context-bound, constant-time runtime budget status reads."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Literal

from framework.budget.context import BudgetContext
from framework.budget.effective_policy import resolve_effective_budget_policy
from framework.budget.identity import BudgetPeriod
from framework.budget.policy import exact_usd
from framework.budget.policy_store import ActiveBudgetPolicy, get_active_budget_policy_in_session
from framework.budget.reporting import BudgetCounterStatus, load_budget_counter_status_in_session

BudgetRuntimeState = Literal["allowed", "near_exhaustion", "denied"]
_NEAR_EXHAUSTION_RATIO = Decimal("0.80")


@dataclass(frozen=True, slots=True)
class ContextBudgetStatus:
    """Status for only the trusted budget context attached to the current run."""

    state: BudgetRuntimeState
    category: Literal["monthly_llm_budget"]
    period_start: str
    policy: ActiveBudgetPolicy
    effective_cap_usd: Decimal
    effective_source: dict[str, object]
    counters: tuple[BudgetCounterStatus, ...]


def _counter_ratio(*, authorized: Decimal, cap: Decimal) -> Decimal:
    if cap <= 0:
        return Decimal("1")
    return authorized / cap


async def load_context_budget_status_in_session(
    session: Any,
    *,
    budget_context: BudgetContext,
    now: datetime | None = None,
) -> ContextBudgetStatus:
    """Read hard-stop status from indexed balances without scanning usage events."""

    instant = now or datetime.now(timezone.utc)
    if instant.tzinfo is None:
        raise ValueError("budget status instant must be timezone-aware")
    period = BudgetPeriod.from_instant(instant)
    active = await get_active_budget_policy_in_session(
        session,
        policy_id=budget_context.policy_template_id,
    )
    effective = resolve_effective_budget_policy(
        budget_context=budget_context,
        active_template=active,
    )
    counters = await load_budget_counter_status_in_session(
        session,
        period_start=period.period_start,
        budget_context=budget_context,
    )

    cap = exact_usd(effective.document.monthly_cap_usd)
    primary = next((item for item in counters if item.counter_kind == "primary"), None)
    ratios = [_counter_ratio(authorized=Decimal("0"), cap=cap)]
    denied = False
    if primary is not None:
        ratios[0] = _counter_ratio(authorized=primary.authorized_cost_usd, cap=cap)
        denied = primary.over_limit or primary.authorized_cost_usd >= cap
    for counter in counters:
        if counter is primary:
            continue
        ratios.append(
            _counter_ratio(
                authorized=counter.authorized_cost_usd,
                cap=counter.monthly_cap_usd,
            )
        )
        denied = denied or counter.over_limit or counter.authorized_cost_usd >= counter.monthly_cap_usd

    state: BudgetRuntimeState
    if denied:
        state = "denied"
    elif max(ratios) >= _NEAR_EXHAUSTION_RATIO:
        state = "near_exhaustion"
    else:
        state = "allowed"
    return ContextBudgetStatus(
        state=state,
        category="monthly_llm_budget",
        period_start=period.period_start.isoformat(),
        policy=active,
        effective_cap_usd=cap,
        effective_source=dict(effective.source),
        counters=counters,
    )


__all__ = [
    "BudgetRuntimeState",
    "ContextBudgetStatus",
    "load_context_budget_status_in_session",
]
