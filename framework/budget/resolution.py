"""Resolve portable budget policy into one bounded provider-attempt counter set."""

from __future__ import annotations

from dataclasses import dataclass, fields
from decimal import Decimal

from framework.budget.context import BudgetContext, BudgetGuardrailResolutionStatus
from framework.budget.identity import (
    MAX_BUDGET_COUNTERS_PER_OPERATION,
    BudgetCounterSpec,
    canonical_budget_subject_key,
    canonical_dimension_set_key,
    validate_counter_set,
)
from framework.budget.policy import BudgetPolicyDocument, exact_usd


class BudgetPolicyResolutionUnavailable(RuntimeError):
    """A configured hard guardrail cannot be resolved from trusted identity."""


@dataclass(frozen=True, slots=True)
class BudgetAttemptDimensions:
    """Server-known dimensions available before one provider attempt."""

    requested_model: str | None = None
    resolved_model: str | None = None
    model_family: str | None = None
    provider: str | None = None
    operation: str | None = None
    service_tier: str | None = None
    agent_id: str | None = None

    def __post_init__(self) -> None:
        for item in fields(self):
            value = getattr(self, item.name)
            if value is not None and (not value or value != value.strip() or len(value) > 200):
                raise ValueError(f"{item.name} must be normalized and at most 200 characters")

    def as_mapping(self) -> dict[str, str]:
        return {item.name: value for item in fields(self) if (value := getattr(self, item.name)) is not None}


def _counter(
    *,
    subject_key: str,
    counter_kind: str,
    dimensions: dict[str, str],
    monthly_cap_usd: Decimal,
    reservation_usd: Decimal,
) -> BudgetCounterSpec:
    normalized_dimensions = tuple(sorted(dimensions.items()))
    return BudgetCounterSpec(
        subject_key=subject_key,
        counter_kind=counter_kind,
        dimension_set_key=canonical_dimension_set_key(dimensions),
        monthly_cap_usd=monthly_cap_usd,
        reservation_usd=reservation_usd,
        dimensions=normalized_dimensions,
    )


def resolve_budget_counters(
    *,
    budget_context: BudgetContext,
    policy: BudgetPolicyDocument,
    reservation_usd: Decimal,
    attempt_dimensions: BudgetAttemptDimensions,
    provider_maximum: int = MAX_BUDGET_COUNTERS_PER_OPERATION,
) -> tuple[BudgetCounterSpec, ...]:
    """Resolve applicable hard-stop counters without product-specific vocabulary."""

    reservation = exact_usd(reservation_usd)
    if reservation <= 0:
        raise ValueError("reservation_usd must be positive")
    subject_key = canonical_budget_subject_key(budget_context)
    counters = [
        _counter(
            subject_key=subject_key,
            counter_kind="primary",
            dimensions={},
            monthly_cap_usd=policy.monthly_cap_usd,
            reservation_usd=reservation,
        )
    ]
    identity = budget_context.guardrail_identity
    enabled_kinds = set(budget_context.enabled_guardrail_kinds)

    if policy.user_budget_enabled and "user" in enabled_kinds:
        if (
            identity is None
            or identity.status is not BudgetGuardrailResolutionStatus.RESOLVED
            or identity.user_id is None
        ):
            raise BudgetPolicyResolutionUnavailable(
                "The configured user budget cannot be resolved from trusted identity"
            )
        counters.append(
            _counter(
                subject_key=subject_key,
                counter_kind="user",
                dimensions={"user_id": identity.user_id},
                monthly_cap_usd=policy.user_monthly_cap_usd or Decimal("0"),
                reservation_usd=reservation,
            )
        )

    enabled_team_rules = tuple(
        rule
        for rule in policy.counter_rules.values()
        if rule.enabled and rule.counter_kind == "team" and "team" in enabled_kinds
    )
    if enabled_team_rules and (
        identity is None
        or identity.status in {BudgetGuardrailResolutionStatus.UNAVAILABLE, BudgetGuardrailResolutionStatus.OVER_K}
    ):
        raise BudgetPolicyResolutionUnavailable("Configured team budgets cannot be resolved from trusted identity")

    attempt_values = attempt_dimensions.as_mapping()
    team_ids = set(identity.team_ids) if identity is not None else set()
    for rule in policy.counter_rules.values():
        if not rule.enabled:
            continue
        selector_name, selector_value = next(iter(rule.selector.items()))
        if rule.counter_kind == "team":
            applies = "team" in enabled_kinds and selector_value in team_ids
        else:
            applies = attempt_values.get(selector_name) == selector_value
        if not applies:
            continue
        counters.append(
            _counter(
                subject_key=subject_key,
                counter_kind=rule.counter_kind,
                dimensions=rule.selector,
                monthly_cap_usd=rule.monthly_cap_usd,
                reservation_usd=reservation,
            )
        )

    return validate_counter_set(tuple(counters), provider_maximum=provider_maximum)


__all__ = [
    "BudgetAttemptDimensions",
    "BudgetPolicyResolutionUnavailable",
    "resolve_budget_counters",
]
