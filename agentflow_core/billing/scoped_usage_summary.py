"""Extension-authorized reporting over the canonical hourly/daily read model."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
from typing import Any, LiteralString

import sqlalchemy as sa

from agentflow_core.billing.usage_summary import reporting_windows_cte
from agentflow_core.budget.contributions import BudgetReportingEntitlement
from agentflow_core.budget.identity import canonical_budget_subject_key, canonical_budget_subject_key_for
from agentflow_core.budget.reporting import BudgetLineageRollup, BudgetRollupRow
from agentflow_core.plugins.budget_context import BudgetContext


class ReportingCoverageUnavailable(RuntimeError):
    """The background worker has not published a complete report window."""


def reporting_scope_predicate(
    entitlement: BudgetReportingEntitlement, context: BudgetContext
) -> tuple[LiteralString, dict[str, object]]:
    if entitlement.mode == "all":
        return "", {}
    params: dict[str, object] = {
        "attribution_keys": [
            canonical_budget_subject_key_for(subject, context_provider=context.provider)
            for subject in entitlement.attribution_subjects
        ]
    }
    predicate = " AND attribution_subject_key = ANY(CAST(:attribution_keys AS text[]))"
    required = entitlement.required_lineage_subject
    if required is not None:
        params["required_lineage"] = json.dumps(
            [{"provider": required.provider, "subjectType": required.subject_type, "subjectId": required.subject_id}]
        )
        predicate += " AND budget_reporting_lineage @> CAST(:required_lineage AS jsonb)"
    return predicate, params


async def load_scoped_usage_summary(
    session: Any,
    *,
    tenant: str,
    since: date,
    now: datetime,
    entitlement: BudgetReportingEntitlement,
    context: BudgetContext,
) -> tuple[tuple[BudgetRollupRow, ...], tuple[BudgetLineageRollup, ...], Decimal]:
    """All sections and funding spend share one coverage/ledger snapshot.

    Funding is selected by the trusted extension-resolved funder; analytical
    visibility is independently constrained by its reporting entitlement.
    Neither is reconstructed from today's account partition settings.
    """
    predicate, scope_params = reporting_scope_predicate(entitlement, context)
    month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    start = datetime.combine(since, datetime.min.time(), tzinfo=timezone.utc)
    rows = (
        (
            await session.execute(
                sa.text(
                    reporting_windows_cte(scope_sql=predicate, include_funder=True)  # noqa: S608  # QRY-5[sql-builder]: `predicate` is the literal attribution/lineage filter built above; keys bind as params
                    + """
        SELECT (SELECT ready FROM coverage) AS ready,
        (SELECT COALESCE(json_agg(r), '[]'::json)::text FROM (
            SELECT dimension, provider, model_name, user_id, principal_type, agent_id, agent_name,
                SUM(total_cost_usd) AS cost, SUM(embedding_cost_usd) AS embedding_cost,
                SUM(input_tokens) AS input_tokens, SUM(output_tokens) AS output_tokens,
                SUM(cached_tokens) AS cached_tokens, SUM(cache_write_tokens) AS cache_write_tokens,
                SUM(reasoning_tokens) AS reasoning_tokens, SUM(requests) AS requests
            FROM reporting_rows WHERE created_at >= :start
            GROUP BY dimension, provider, model_name, user_id, principal_type, agent_id, agent_name
            ORDER BY (dimension = 'total') DESC, SUM(total_cost_usd) DESC, dimension, provider, model_name,
                user_id, principal_type, agent_id, agent_name
            LIMIT 500
        ) r) AS rollups,
        (SELECT COALESCE(json_agg(l), '[]'::json)::text FROM (
            SELECT member->>'provider' AS provider, member->>'subjectType' AS subject_type,
                member->>'subjectId' AS subject_id,
                SUM(CASE WHEN attribution_provider = member->>'provider'
                    AND attribution_subject_type = member->>'subjectType'
                    AND attribution_subject_id = member->>'subjectId' THEN total_cost_usd ELSE 0 END) AS direct_cost,
                SUM(CASE WHEN attribution_provider = member->>'provider'
                    AND attribution_subject_type = member->>'subjectType'
                    AND attribution_subject_id = member->>'subjectId'
                    THEN 0 ELSE total_cost_usd END) AS descendant_cost,
                SUM(CASE WHEN attribution_provider = member->>'provider'
                    AND attribution_subject_type = member->>'subjectType'
                    AND attribution_subject_id = member->>'subjectId' THEN requests ELSE 0 END) AS direct_requests,
                SUM(CASE WHEN attribution_provider = member->>'provider'
                    AND attribution_subject_type = member->>'subjectType'
                    AND attribution_subject_id = member->>'subjectId' THEN 0 ELSE requests END) AS descendant_requests
            FROM reporting_rows CROSS JOIN LATERAL jsonb_array_elements(budget_reporting_lineage) member
            WHERE dimension = 'total' AND created_at >= :start
            GROUP BY 1,2,3
        ) l) AS lineage,
        (SELECT COALESCE(SUM(total_cost_usd), 0) FROM daily_rows
            WHERE dimension = 'total' AND budget_subject_key = :funder
                AND usage_day >= CAST(:month AS date)) AS funded_cost
    """
                ),
                {
                    "tenant": tenant,
                    "today": now.replace(hour=0, minute=0, second=0, microsecond=0),
                    "hour": now.replace(minute=0, second=0, microsecond=0),
                    "until": now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1),
                    "earliest": min(start, month),
                    "start": start,
                    "month": month,
                    "funder": canonical_budget_subject_key(context),
                    **scope_params,
                },
            )
        )
        .mappings()
        .one()
    )
    if not rows["ready"]:
        raise ReportingCoverageUnavailable("Cost reporting coverage is refreshing")
    rollups = []
    for row in json.loads(rows["rollups"], parse_float=Decimal):
        dimensions = tuple(
            (key, str(row[key]))
            for key in ("provider", "model_name", "user_id", "principal_type", "agent_id", "agent_name")
            if row[key] is not None
        )
        rollups.append(
            BudgetRollupRow(
                rollup_schema=row["dimension"],
                dimensions=dimensions,
                total_cost_usd=Decimal(row["cost"]),
                embedding_cost_usd=Decimal(row["embedding_cost"]),
                input_tokens=int(row["input_tokens"]),
                output_tokens=int(row["output_tokens"]),
                cached_tokens=int(row["cached_tokens"]),
                cache_write_tokens=int(row["cache_write_tokens"]),
                reasoning_tokens=int(row["reasoning_tokens"]),
                request_count=int(row["requests"]),
            )
        )
    lineage = tuple(
        BudgetLineageRollup(
            provider=row["provider"],
            subject_type=row["subject_type"],
            subject_id=row["subject_id"],
            direct_cost_usd=Decimal(row["direct_cost"]),
            descendant_cost_usd=Decimal(row["descendant_cost"]),
            direct_requests=int(row["direct_requests"]),
            descendant_requests=int(row["descendant_requests"]),
        )
        for row in json.loads(rows["lineage"], parse_float=Decimal)
    )
    return tuple(rollups), lineage, Decimal(rows["funded_cost"])
