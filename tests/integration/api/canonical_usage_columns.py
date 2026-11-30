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
from decimal import Decimal
import json
from typing import Any
import uuid

import sqlalchemy as sa

from framework.billing.execution_charges import BillableLineItem, ChargeSource, ExecutionCharge
from framework.budget.identity import TenantShardIdentity, canonical_budget_subject_key
from framework.budget.policy import exact_usd
from framework.budget.providers import tenant_budget_context

_BUDGET_COLUMNS = (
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
_EXECUTION_CHARGE_COLUMNS = (
    "accounting_contract_version",
    "usage_event_digest",
    "billable_line_items",
    "charge_source",
    "charge_currency",
    "charge_digest",
    "charge_source_reference",
    "installation_id",
    "billing_scope_id",
    "credential_version_id",
    "rate_card_id",
)
CANONICAL_USAGE_COLUMNS = (*_BUDGET_COLUMNS, *_EXECUTION_CHARGE_COLUMNS)

CANONICAL_USAGE_VALUES_SQL = ", ".join(
    f"CAST(:{column} AS jsonb)" if column == "billable_line_items" else f":{column}"
    for column in CANONICAL_USAGE_COLUMNS
)

CANONICAL_USAGE_COLUMNS_SQL = ", ".join(CANONICAL_USAGE_COLUMNS)


async def truncate_exact_usage_events(session: Any) -> None:
    """Clear immutable spend fixtures from a disposable serial-test database.

    The ledger and the ``tenant_month_spend`` counter are two records of the same
    spend, maintained together by an AFTER INSERT trigger. Clearing only the
    ledger would leave the counter holding the previous test's spend, and the
    budget preflight reads the counter.
    """

    await session.execute(sa.text("TRUNCATE TABLE llm_usage_events, tenant_month_spend CASCADE"))


def _budget_params(*, tenant_name: str, created_at: datetime | None) -> dict[str, object]:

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


def _execution_charge(
    *,
    total_cost_usd: Decimal,
    charge_source: ChargeSource,
) -> ExecutionCharge:
    source_reference = "test-rate-card-canonical" if charge_source == "rate_card" else "test-provider-receipt-canonical"
    return ExecutionCharge(
        source=charge_source,
        lines=(
            BillableLineItem(
                meter="provider_request_total",
                quantity=Decimal("1"),
                unit="request",
                unit_size=Decimal("1"),
                unit_price=total_cost_usd,
                amount=total_cost_usd,
                rate_entry_id="test-rate-entry-canonical" if charge_source == "rate_card" else None,
            ),
        ),
        total=total_cost_usd,
        source_reference=source_reference,
    )


def canonical_usage_params(
    *,
    tenant_name: str,
    created_at: datetime | None,
    total_cost_usd: Decimal | str | int = Decimal("0"),
    charge_source: ChargeSource = "rate_card",
) -> dict[str, object]:
    """Bind canonical budget and exact-charge values for a direct SQL seed."""

    total = Decimal(str(total_cost_usd))
    charge = _execution_charge(total_cost_usd=total, charge_source=charge_source)
    charge_payload = charge.to_payload()
    return {
        **_budget_params(tenant_name=tenant_name, created_at=created_at),
        "accounting_contract_version": 1,
        # Direct SQL seeds bypass the event encoder; the table contract still
        # requires an immutable event identity.
        "usage_event_digest": "0" * 64,
        "billable_line_items": json.dumps(charge_payload["lines"], separators=(",", ":"), sort_keys=True),
        "charge_source": charge.source,
        "charge_currency": charge.currency,
        "charge_digest": charge.digest,
        "charge_source_reference": charge.source_reference,
        "installation_id": "00000000-0000-4000-8000-000000000001",
        "billing_scope_id": f"test-scope:{tenant_name}",
        "credential_version_id": "test-credential-v1",
        "rate_card_id": charge.source_reference if charge.source == "rate_card" else None,
    }


def canonical_usage_payload_fields(
    *,
    tenant_name: str,
    created_at: datetime | None,
    total_cost_usd: Decimal | str | int,
    charge_source: ChargeSource = "rate_card",
) -> dict[str, object]:
    """Same identity in the shape the outbox payload expects.

    The writer projects these onto the same columns; it just takes the period as
    an ISO string rather than a date.
    """

    total = Decimal(str(total_cost_usd))
    charge = _execution_charge(total_cost_usd=total, charge_source=charge_source)
    charge_payload = charge.to_payload()
    budget = _budget_params(tenant_name=tenant_name, created_at=created_at)
    period_start = budget.pop("budget_period_start")
    return {
        **budget,
        "budget_period_start": period_start.isoformat(),
        "billable_line_items": charge_payload["lines"],
        "charge_source": charge.source,
        "charge_currency": charge.currency,
        "charge_digest": charge.digest,
        "charge_source_reference": charge.source_reference,
        "installation_id": "00000000-0000-4000-8000-000000000001",
        "billing_scope_id": f"test-scope:{tenant_name}",
        "credential_version_id": "test-credential-v1",
        "rate_card_id": charge.source_reference if charge.source == "rate_card" else None,
        "accounting_contract_version": 1,
    }


async def seed_settled_reporting_attempt(
    session: Any,
    *,
    key: str,
    digest: str,
    tenant: str,
    subject: str,
    period: object,
    provider: str,
    model: str,
    total: Decimal,
) -> None:
    """Seed the upstream ledger relationships used by read-model and outbox integration tests."""
    params = {
        "id": uuid.uuid4(),
        "key": key,
        "digest": digest,
        "tenant": tenant,
        "subject": subject,
        "period": period,
        "provider": provider,
        "model": model,
        "amount": exact_usd(total),
        "shard": TenantShardIdentity.from_tenant_database(environment="test", tenant_database=tenant).tenant_shard_key,
    }
    await session.execute(
        sa.text("""
        INSERT INTO funder_authorities (subject_key,period_start,tenant_name,environment,shard_key,generation,
            policy_digest,cap_usd,status)
        VALUES (:subject,:period,:tenant,'test',:shard,gen_random_uuid(),:digest,100000,'active')
        ON CONFLICT (subject_key,period_start) DO NOTHING
    """),
        params,
    )
    await session.execute(
        sa.text("""
        INSERT INTO provider_attempt_evidence (attempt_id,tenant_name,usage_event_key,created_at,phase,
            provider,model_name,budget_subject_key,budget_period_start,reserved_ceiling_usd,evidence,evidence_digest)
        VALUES (:id,:tenant,:key,now(),'pre_dispatch',:provider,:model,:subject,:period,
            greatest(:amount,1),'{}',:digest)
    """),
        params,
    )
    await session.execute(
        sa.text("""
        INSERT INTO funder_attempt_bindings (attempt_id,subject_key,period_start,generation,evidence_digest,ceiling_usd)
        SELECT :id,subject_key,period_start,generation,:digest,greatest(:amount,1)
        FROM funder_authorities WHERE subject_key=:subject AND period_start=:period
    """),
        params,
    )
    await session.execute(
        sa.text("""
        INSERT INTO provider_attempt_transitions (attempt_id,phase,payload) VALUES
            (:id,'dispatchable','{}'),(:id,'settled',jsonb_build_object('usage_event_digest',CAST(:digest AS text)))
    """),
        params,
    )
    for phase in ("dispatchable", "settled"):
        await session.execute(
            sa.text("UPDATE provider_attempt_evidence SET phase=:phase WHERE attempt_id=:id"),
            {**params, "phase": phase},
        )
    await session.execute(
        sa.text("""
        INSERT INTO funder_delivery_events (event_id,attempt_id,kind,transition_phase,outcome_digest,budget_charge_usd)
        VALUES (gen_random_uuid(),:id,'settle','settled',:digest,:amount)
    """),
        params,
    )
