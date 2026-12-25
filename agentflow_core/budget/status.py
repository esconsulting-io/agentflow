"""Context-bound, constant-time runtime budget status reads.

Status comes from the same funder authority that admission enforces (the
Redis funder state fenced by ``funder_authorities``), exactly like
``GET /api/budget``. It never reads the retired 0195 balance tables and never
scans usage events.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Literal, Protocol

from agentflow_core.budget.active_policy import ActiveBudgetPolicy, get_active_budget_policy_in_session
from agentflow_core.budget.effective_policy import resolve_effective_budget_policy
from agentflow_core.budget.funder_authority import AuthorityUnavailable, FunderFence, FunderState
from agentflow_core.budget.funder_runtime import (
    AuthorityInitializing,
    AuthorityNotEnrolled,
    load_runtime_fence_in_session,
    runtime_authority,
)
from agentflow_core.budget.identity import BudgetPeriod
from agentflow_core.budget.policy import exact_usd
from agentflow_core.plugins.budget_context import BudgetContext

BudgetRuntimeState = Literal["allowed", "near_exhaustion", "denied"]
_NEAR_EXHAUSTION_RATIO = Decimal("0.80")


class FunderStateReader(Protocol):
    async def read(self, fence: FunderFence) -> FunderState: ...


@dataclass(frozen=True, slots=True)
class BudgetStatusInputs:
    """SQL-side inputs for one status read; the Redis read happens after the session closes."""

    period_start: str
    policy: ActiveBudgetPolicy
    effective_cap_usd: Decimal
    effective_source: dict[str, object]
    fence: FunderFence | None


@dataclass(frozen=True, slots=True)
class ContextBudgetStatus:
    """Status for only the trusted budget context attached to the current run."""

    state: BudgetRuntimeState
    category: Literal["monthly_llm_budget"]
    period_start: str
    policy: ActiveBudgetPolicy
    effective_cap_usd: Decimal
    effective_source: dict[str, object]
    settled_usd: Decimal
    reserved_usd: Decimal


async def load_budget_status_inputs_in_session(
    session: Any,
    *,
    budget_context: BudgetContext,
    now: datetime | None = None,
) -> BudgetStatusInputs:
    """Read the saved policy and the enrolled funder fence in the caller's transaction.

    ``fence`` is ``None`` when no funder is enrolled for the month yet (first use
    opens it from saved policy with zero spend) or first use is still publishing.
    Any other unavailable authority raises ``AuthorityUnavailable``.
    """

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
    cap = exact_usd(effective.document.monthly_cap_usd)
    fence: FunderFence | None
    try:
        fence = await load_runtime_fence_in_session(session, context=budget_context, instant=instant)
    except (AuthorityNotEnrolled, AuthorityInitializing):
        fence = None
    if fence is not None and fence.cap_usd != cap:
        raise AuthorityUnavailable("Saved budget policy is awaiting admission synchronization")
    return BudgetStatusInputs(
        period_start=period.period_start.isoformat(),
        policy=active,
        effective_cap_usd=cap,
        effective_source=dict(effective.source),
        fence=fence,
    )


def budget_runtime_state(*, authorized: Decimal, cap: Decimal) -> BudgetRuntimeState:
    """Coarse state with the same cap comparison admission uses."""

    if cap <= 0 or authorized >= cap:
        return "denied"
    if authorized / cap >= _NEAR_EXHAUSTION_RATIO:
        return "near_exhaustion"
    return "allowed"


async def read_context_budget_status(
    inputs: BudgetStatusInputs,
    *,
    authority: FunderStateReader | None = None,
) -> ContextBudgetStatus:
    """Read settled and reserved spend from the funder authority; call with no SQL session open."""

    settled = Decimal("0")
    reserved = Decimal("0")
    if inputs.fence is not None:
        state = await (authority or runtime_authority()).read(inputs.fence)
        settled = state.settled_usd
        reserved = state.reserved_usd
    return ContextBudgetStatus(
        state=budget_runtime_state(authorized=settled + reserved, cap=inputs.effective_cap_usd),
        category="monthly_llm_budget",
        period_start=inputs.period_start,
        policy=inputs.policy,
        effective_cap_usd=inputs.effective_cap_usd,
        effective_source=inputs.effective_source,
        settled_usd=settled,
        reserved_usd=reserved,
    )


__all__ = [
    "BudgetRuntimeState",
    "BudgetStatusInputs",
    "ContextBudgetStatus",
    "FunderStateReader",
    "budget_runtime_state",
    "load_budget_status_inputs_in_session",
    "read_context_budget_status",
]
