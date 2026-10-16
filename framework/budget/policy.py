"""Portable, provider-neutral budget policy document contracts."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import ROUND_UP, Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

MONEY_QUANTUM = Decimal("0.00000001")
COUNTER_RULE_SCHEMA_VERSION = 1
MAX_BUDGET_COUNTER_RULES = 128

CounterKind = Literal[
    "team",
    "requested_model",
    "resolved_model",
    "model_family",
    "provider",
    "operation",
    "service_tier",
    "agent",
]

_COUNTER_DIMENSION: dict[str, str] = {
    "team": "team_id",
    "requested_model": "requested_model",
    "resolved_model": "resolved_model",
    "model_family": "model_family",
    "provider": "provider",
    "operation": "operation",
    "service_tier": "service_tier",
    "agent": "agent_id",
}


def exact_usd(value: Decimal | str | int) -> Decimal:
    """Normalize budget money to PostgreSQL ``NUMERIC(14, 8)`` precision."""

    amount = value if isinstance(value, Decimal) else Decimal(str(value))
    if not amount.is_finite() or amount < 0:
        raise ValueError("USD amount must be finite and non-negative")
    return amount.quantize(MONEY_QUANTUM, rounding=ROUND_UP)


class BudgetCounterRule(BaseModel):
    """One administrator-configured rule over a registered preflight dimension."""

    schema_version: Literal[1] = COUNTER_RULE_SCHEMA_VERSION
    counter_kind: CounterKind
    selector: dict[str, str]
    monthly_cap_usd: Decimal = Field(ge=0, decimal_places=8, allow_inf_nan=False)
    enabled: bool = True
    label: str | None = Field(default=None, min_length=1, max_length=120)

    model_config = ConfigDict(extra="forbid", frozen=True)

    @field_validator("monthly_cap_usd")
    @classmethod
    def _normalize_cap(cls, value: Decimal) -> Decimal:
        return exact_usd(value)

    @model_validator(mode="after")
    def _validate_registered_selector(self) -> BudgetCounterRule:
        expected_dimension = _COUNTER_DIMENSION[self.counter_kind]
        if set(self.selector) != {expected_dimension}:
            raise ValueError(f"{self.counter_kind} rules require selector {expected_dimension!r}")
        selector_value = self.selector[expected_dimension]
        if not selector_value or selector_value != selector_value.strip() or len(selector_value) > 200:
            raise ValueError("Budget rule selector values must be normalized and at most 200 characters")
        return self


def parse_budget_counter_rules(raw_rules: object) -> dict[str, BudgetCounterRule]:
    """Validate a bounded rule map while rejecting semantic duplicates."""

    if not isinstance(raw_rules, Mapping):
        raise ValueError("budget.counter_rules must be an object keyed by rule ID")
    if len(raw_rules) > MAX_BUDGET_COUNTER_RULES:
        raise ValueError(f"budget.counter_rules supports at most {MAX_BUDGET_COUNTER_RULES} rules")
    parsed: dict[str, BudgetCounterRule] = {}
    semantic_selectors: set[tuple[str, str, str]] = set()
    for raw_rule_id, raw_rule in raw_rules.items():
        if not isinstance(raw_rule_id, str) or not raw_rule_id or raw_rule_id != raw_rule_id.strip():
            raise ValueError("Budget rule IDs must be normalized non-empty strings")
        if len(raw_rule_id) > 120:
            raise ValueError("Budget rule IDs must be at most 120 characters")
        rule = raw_rule if isinstance(raw_rule, BudgetCounterRule) else BudgetCounterRule.model_validate(raw_rule)
        dimension_name = _COUNTER_DIMENSION[rule.counter_kind]
        semantic_key = (rule.counter_kind, dimension_name, rule.selector[dimension_name])
        if semantic_key in semantic_selectors:
            raise ValueError("Budget policy contains duplicate semantic selectors")
        semantic_selectors.add(semantic_key)
        parsed[raw_rule_id] = rule
    return dict(sorted(parsed.items()))


class BudgetPolicyDocument(BaseModel):
    """Immutable policy template persisted by core and seeded by extensions."""

    schema_version: Literal[1] = 1
    monthly_cap_usd: Decimal = Field(ge=0, decimal_places=8, allow_inf_nan=False)
    user_budget_enabled: bool = False
    user_monthly_cap_usd: Decimal | None = Field(default=None, ge=0, decimal_places=8, allow_inf_nan=False)
    counter_rules: dict[str, BudgetCounterRule] = Field(default_factory=dict)

    model_config = ConfigDict(extra="forbid", frozen=True)

    @field_validator("monthly_cap_usd", "user_monthly_cap_usd")
    @classmethod
    def _normalize_cap(cls, value: Decimal | None) -> Decimal | None:
        return exact_usd(value) if value is not None else None

    @model_validator(mode="after")
    def _validate_user_guardrail(self) -> BudgetPolicyDocument:
        if self.user_budget_enabled and self.user_monthly_cap_usd is None:
            raise ValueError("enabled user budgets require user_monthly_cap_usd")
        return self

    @field_validator("counter_rules", mode="before")
    @classmethod
    def _normalize_rules(cls, value: object) -> dict[str, BudgetCounterRule]:
        return parse_budget_counter_rules(value)


def require_single_funder_policy(document: BudgetPolicyDocument) -> None:
    """User limits constrain the actor; they do not introduce another funder.

    Admission verifies user exposure against the durable attempt journal before
    granting provider permission. Additional dimension rules remain unsupported.
    """

    if document.counter_rules:
        raise ValueError(
            "Redis chat admission currently supports one primary funder only; "
            "policies with additional counter rules cannot be activated"
        )


def registered_counter_rule_types() -> Sequence[dict[str, object]]:
    """Return the bounded server-advertised rule vocabulary for admin clients."""

    return tuple(
        {
            "counter_kind": counter_kind,
            "schema_version": COUNTER_RULE_SCHEMA_VERSION,
            "selector_dimension": dimension,
        }
        for counter_kind, dimension in _COUNTER_DIMENSION.items()
    )


__all__ = [
    "BudgetCounterRule",
    "BudgetPolicyDocument",
    "COUNTER_RULE_SCHEMA_VERSION",
    "CounterKind",
    "MAX_BUDGET_COUNTER_RULES",
    "MONEY_QUANTUM",
    "exact_usd",
    "parse_budget_counter_rules",
    "registered_counter_rule_types",
]
