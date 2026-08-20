"""Canonical budget columns for tests that seed llm_usage_events directly.

A migrated database activates the canonical budget schema immediately - a new
install has no legacy rows to migrate - and from that point a trigger rejects
any usage row written without a budget subject. Production writers always carry
one, resolved from the authenticated principal. A test that seeds rows with raw
SQL has to supply the same shape, or it is exercising a write the system no
longer accepts.
"""

from __future__ import annotations

from datetime import date, datetime

from framework.budget.identity import canonical_budget_subject_key
from framework.budget.providers import tenant_budget_context

CANONICAL_USAGE_COLUMNS = (
    "budget_provider",
    "budget_subject_type",
    "budget_subject_id",
    "budget_subject_key",
    "attribution_provider",
    "attribution_subject_type",
    "attribution_subject_id",
    "attribution_subject_key",
    "budget_period_start",
)

CANONICAL_USAGE_VALUES_SQL = ", ".join(f":{column}" for column in CANONICAL_USAGE_COLUMNS)

CANONICAL_USAGE_COLUMNS_SQL = ", ".join(CANONICAL_USAGE_COLUMNS)


def canonical_usage_params(*, tenant_name: str, created_at: datetime | None) -> dict[str, object]:
    """Bind values a tenant-subject usage row carries after canonical activation."""

    context = tenant_budget_context(tenant_name)
    subject_key = canonical_budget_subject_key(context)
    period_start = (created_at.date() if created_at is not None else date.today()).replace(day=1)
    return {
        "budget_provider": context.provider,
        "budget_subject_type": context.primary_subject.subject_type,
        "budget_subject_id": context.primary_subject.subject_id,
        "budget_subject_key": subject_key,
        # Attribution mirrors the budget subject for tenant-wide spend: nothing
        # narrower incurred it.
        "attribution_provider": context.provider,
        "attribution_subject_type": context.primary_subject.subject_type,
        "attribution_subject_id": context.primary_subject.subject_id,
        "attribution_subject_key": subject_key,
        "budget_period_start": period_start,
    }


def canonical_usage_payload_fields(*, tenant_name: str, created_at: datetime | None) -> dict[str, object]:
    """Same identity in the shape the outbox payload expects.

    The writer projects these onto the same columns; it just takes the period as
    an ISO string rather than a date.
    """

    params = canonical_usage_params(tenant_name=tenant_name, created_at=created_at)
    period_start = params.pop("budget_period_start")
    return {**params, "budget_period_start": period_start.isoformat()}
