"""The user baseline read stays exact while its cost tracks the period, not the tenant's history."""

from collections import Counter
from datetime import timedelta
from decimal import Decimal
import json
import uuid

import pytest
import sqlalchemy as sa

from agentflow_core.budget.funder_admission import admit_prepared_attempt
from agentflow_core.budget.funder_delivery import deliver_funder_events, fence_from_row
from agentflow_core.budget.funder_reconciliation import reconcile_due_funders
from agentflow_core.budget.user_reconciliation import read_user_exposure_rows
from agentflow_core.plugins.budget_principals import BOT_PRINCIPAL_SQL_PATTERNS
from tests.integration.test_durable_attempt_evidence import record
from tests.integration.test_funder_admission import prepared
from tests.integration.test_funder_recovery import recovery_stack

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

TENANT = "budget-disposable"
BOT = "afp:v1:service:c2xhY2stYm90:qa-bot"

# The read as it stood before it was bounded to the period: joins the whole opening view and aggregates every
# adjustment, and filters evidence funding before the period join. Every result must stay identical to it.
_VIEW_REFERENCE_SQL = """
    WITH bound AS (
        SELECT p.evidence #>> '{dispatch_evidence,funding,user_id}' AS user_id,
            b.attempt_id, b.evidence_digest, b.ceiling_usd,
            coalesce(e.sequence,0) AS sequence,
            coalesce(e.budget_charge_usd,0) AS charge,
            CASE WHEN e.sequence IS NULL THEN b.ceiling_usd ELSE 0 END AS reserved,
            (e.sequence IS NOT NULL AND a.status='retired' AND r.completed_at IS NOT NULL
             AND a.generation=r.generation AND a.epoch=r.epoch+1
             AND b.enrollment_order<=r.enrollment_cutoff
             AND e.sequence<=r.event_cutoff AND e.sequence<=a.replay_cutoff) AS retired_journal
        FROM funder_attempt_bindings b JOIN provider_attempt_evidence p USING(attempt_id)
        LEFT JOIN LATERAL (
            SELECT sequence,budget_charge_usd FROM funder_delivery_events
            WHERE attempt_id=b.attempt_id ORDER BY sequence DESC LIMIT 1
        ) e ON true
        LEFT JOIN funder_authorities a ON a.subject_key=b.subject_key AND a.period_start=b.period_start
            AND a.tenant_name=p.tenant_name
        LEFT JOIN funder_rebuild_runs r ON r.run_id=a.lease_token
        WHERE p.tenant_name=:tenant AND b.period_start=:period
            AND (p.evidence #>> '{dispatch_evidence,funding,principal_type}'='human'
                 OR (p.evidence #>> '{dispatch_evidence,funding,principal_type}'='service'
                     AND p.evidence #>> '{dispatch_evidence,funding,user_id}'
                         LIKE ANY(CAST(:bot_patterns AS text[]))))
    ), opening AS (
        SELECT u.user_id, sum(u.total_cost_usd+coalesce(a.amount,0)) AS charge
        FROM budget_opening_usage o JOIN llm_usage_events u ON u.id=o.usage_event_id
        LEFT JOIN (SELECT usage_event_id,sum(amount_usd) AS amount
            FROM llm_usage_adjustments GROUP BY usage_event_id) a ON a.usage_event_id=u.id
        WHERE u.tenant_name=:tenant AND u.user_id IS NOT NULL
            AND (u.principal_type='human' OR u.principal_type IS NULL
                 OR (u.principal_type='service' AND u.user_id LIKE ANY(CAST(:bot_patterns AS text[]))))
            AND coalesce(u.budget_period_start,
                date_trunc('month',u.created_at AT TIME ZONE 'UTC')::date)=:period
        GROUP BY u.user_id
    )
    SELECT user_id,attempt_id,evidence_digest,ceiling_usd,sequence,charge,reserved,retired_journal FROM bound
    UNION ALL
    SELECT user_id,NULL,NULL,0,0,charge,0,false FROM opening
"""


def _rows(rows):
    return Counter(tuple(row.values()) for row in rows)


async def _copy_usage_event(session, source, **overrides):
    """Clone a valid receipt with the overridden columns (opening tables are immutable outside this seam)."""
    values = {"id": str(uuid.uuid4()), "usage_event_key": uuid.uuid4().hex, "budget_operation_id": None, **overrides}
    return await session.scalar(
        sa.text("""
            INSERT INTO llm_usage_events
            SELECT (jsonb_populate_record(NULL::llm_usage_events, to_jsonb(u) || CAST(:values AS jsonb))).*
            FROM llm_usage_events u WHERE u.id=:source RETURNING id
        """),
        {"source": source, "values": json.dumps(values, default=str)},
    )


async def test_user_exposure_rows_are_exact_and_identical_to_the_view_reference(monkeypatch):
    async with recovery_stack(monkeypatch, user_cap=Decimal("100"), opening_amounts=(("3", "qa"), ("7", "other"))) as (
        sessions,
        _,
        context,
        fence,
        authority,
    ):
        period, previous = fence.period_start, (fence.period_start - timedelta(days=1)).replace(day=1)
        async with sessions() as session:
            ids = dict((await session.execute(sa.text("SELECT user_id,id FROM llm_usage_events"))).all())
            for event_id, amount in ((ids["qa"], "2"), (ids["qa"], "0.5"), (ids["other"], "-1")):
                await session.execute(
                    sa.text("""
                    INSERT INTO llm_usage_adjustments
                        (adjustment_key,usage_event_id,amount_usd,currency,actor_id,reason,adjustment_digest)
                    VALUES (:key,:event,:amount,'USD','qa','correction',repeat('a',64))
                """),
                    {"key": uuid.uuid4().hex, "event": event_id, "amount": Decimal(amount)},
                )
            await session.commit()
        # A correction to opening spend reopens the funder; recover it before admitting new attempts.
        assert await reconcile_due_funders(sessions, authority) == {"recovered": 1}
        async with sessions() as session:
            fence = fence_from_row(
                (await session.execute(sa.text("SELECT * FROM funder_authorities"))).mappings().one()
            )
        settled = await prepared(context, ceiling=Decimal("0.50"))
        await admit_prepared_attempt(sessions, authority, settled, fence)
        await record(settled)
        await deliver_funder_events(sessions, authority, tenant_id=TENANT)
        held = await prepared(context, ceiling=Decimal("0.75"))
        await admit_prepared_attempt(sessions, authority, held, fence)

        # Each arm of the opening view, plus receipts the baseline must ignore.
        accepted_attempt = uuid.uuid4()
        async with sessions() as session:
            await session.execute(sa.text("SET LOCAL session_replication_role = replica"))
            await session.execute(sa.text("INSERT INTO budget_opening_attempts VALUES (:id)"), {"id": accepted_attempt})
            await _copy_usage_event(session, ids["qa"], user_id="late", provider_attempt_id=accepted_attempt)
            receipts = [
                await _copy_usage_event(session, ids["qa"], user_id=BOT, principal_type="service"),
                await _copy_usage_event(session, ids["qa"], user_id="system-user", principal_type="system"),
                await _copy_usage_event(
                    session,
                    ids["qa"],
                    budget_period_start=None,
                    created_at=f"{previous.isoformat()}T12:00:00+00:00",
                ),
            ]
            for event_id in receipts:
                await session.execute(sa.text("INSERT INTO budget_opening_receipts VALUES (:id)"), {"id": event_id})
            await _copy_usage_event(session, ids["qa"], user_id="unaccounted")
            await session.commit()

        async with sessions() as session:
            for month in (period, previous):
                parameters = {"tenant": TENANT, "period": month, "bot_patterns": BOT_PRINCIPAL_SQL_PATTERNS}
                reference = (await session.execute(sa.text(_VIEW_REFERENCE_SQL), parameters)).mappings().all()
                rows = await read_user_exposure_rows(session, tenant_id=TENANT, period_start=month)
                assert _rows(rows) == _rows(reference)
                if month == previous:
                    assert [(row["user_id"], row["charge"]) for row in rows] == [("qa", Decimal("3"))]
                    continue
                opening = {row["user_id"]: row["charge"] for row in rows if row["attempt_id"] is None}
                assert opening == {"qa": Decimal("5.5"), "other": Decimal("6"), "late": Decimal("3"), BOT: Decimal("3")}
                bound = {
                    row["attempt_id"]: (row["user_id"], row["charge"], row["reserved"])
                    for row in rows
                    if row["attempt_id"] is not None
                }
                assert bound == {
                    uuid.UUID(settled.attempt_id): ("qa", Decimal("0.25"), 0),
                    uuid.UUID(held.attempt_id): ("qa", 0, Decimal("0.75")),
                }
