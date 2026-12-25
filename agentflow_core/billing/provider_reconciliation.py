"""Read-only comparison of a dedicated provider billing account with a tenant ledger."""

import asyncio
from contextlib import closing
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from fractions import Fraction
import json

import httpx
from sqlalchemy import text

from agentflow_core.config import environment as envvars
from agentflow_core.database.connection import get_database, tenant_context
from agentflow_core.llm.providers.bedrock_identity import create_aws_client
from agentflow_core.utils.db_session import session_scope


def provider_billing_headers(provider: str) -> dict[str, str]:
    if provider == "openai":
        return {"Authorization": f"Bearer {envvars.OPENAI_ADMIN_KEY.require()}"}
    if provider == "anthropic":
        return {"x-api-key": envvars.ANTHROPIC_ADMIN_KEY.require()}
    if provider == "bedrock":
        return {}
    raise ValueError(f"Unknown billing provider: {provider}")


async def openai_project_cost(client: httpx.AsyncClient, project_id: str, start: datetime, end: datetime) -> Decimal:
    params = {
        "project_ids[]": project_id,
        "group_by[]": "project_id",
        "start_time": str(int(start.timestamp())),
        "end_time": str(int(end.timestamp())),
        "bucket_width": "1d",
        "limit": "1",
    }
    response = await client.get("https://api.openai.com/v1/organization/costs", params=params)
    response.raise_for_status()
    page = json.loads(response.content, parse_float=Decimal)
    # A single closed day, grouped by its single project, has at most one result.
    if page["has_more"] is not False or len(page["data"]) != 1:
        raise ValueError("Provider did not return one complete daily bucket")
    bucket = page["data"][0]
    if (bucket["start_time"], bucket["end_time"]) != (int(start.timestamp()), int(end.timestamp())):
        raise ValueError("Provider returned a different billing day")
    rows = bucket["results"]
    if not isinstance(rows, list) or len(rows) > 1:
        raise ValueError("Provider returned an unexpected set of projects")
    if not rows:
        return Decimal(0)
    row = rows[0]
    amount = row["amount"]["value"]
    if (
        row["project_id"] != project_id
        or row["amount"]["currency"] != "usd"
        or type(amount) not in (Decimal, int)
        or not Decimal(amount).is_finite()
    ):
        raise ValueError("Provider returned an invalid project cost")
    return Decimal(amount)


async def anthropic_workspace_cost(
    client: httpx.AsyncClient, workspace: str, start: datetime, end: datetime
) -> Decimal:
    response = await client.get(
        "https://api.anthropic.com/v1/organizations/analytics/cost",
        headers={"anthropic-version": "2026-10-21", "anthropic-beta": "analytics-usage-cost-2026-08-24"},
        params={
            "workspace_ids[]": workspace,
            "group_by[]": "workspace_id",
            "time_bucket_width": "1d",
            "starting_at": start.isoformat(),
            "ending_at": end.isoformat(),
        },
    )
    response.raise_for_status()
    page = response.json()
    refreshed = page["data_refreshed_at"]
    rows = page["data"]
    if (
        refreshed is None
        or datetime.fromisoformat(refreshed) < end
        or page["has_more"] is not False
        or not isinstance(rows, list)
        or len(rows) > 1
    ):
        raise ValueError("Provider did not return a complete daily workspace report")
    if not rows:
        return Decimal(0)
    row = rows[0]
    cost = row["cost"]
    if (
        row["group"]["workspace_id"] != workspace
        or cost["currency"] != "USD"
        or datetime.fromisoformat(row["starting_at"]) != start
        or datetime.fromisoformat(row["ending_at"]) != end
        or not isinstance(cost["amount"], str)
    ):
        raise ValueError("Provider returned a different workspace, currency or billing day")
    cents = Decimal(cost["amount"])
    if not cents.is_finite():
        raise ValueError("Provider returned a non-finite cost")
    sign, digits, exponent = cents.as_tuple()
    assert isinstance(exponent, int)
    return Decimal((sign, digits, exponent - 2))


def bedrock_tagged_cost(client, tag_value: str, start: datetime, end: datetime) -> Decimal:
    period = {"Start": start.date().isoformat(), "End": end.date().isoformat()}
    tag = "agentflow-billing-scope"
    response = client.get_cost_and_usage(
        TimePeriod=period,
        Granularity="DAILY",
        Metrics=["UnblendedCost"],
        Filter={"Tags": {"Key": tag, "Values": [tag_value], "MatchOptions": ["EQUALS"]}},
        GroupBy=[{"Type": "TAG", "Key": tag}],
    )
    days = response["ResultsByTime"]
    if response.get("NextPageToken") or len(days) != 1 or days[0]["TimePeriod"] != period:
        raise ValueError("Cost Explorer did not return the complete billing day")
    day = days[0]
    if day["Estimated"]:
        raise ValueError("Cost Explorer still marks this billing day as estimated")
    groups = day["Groups"]
    if len(groups) != 1 or groups[0]["Keys"] != [f"{tag}${tag_value}"]:
        raise ValueError("Cost Explorer did not identify costs for this billing scope tag")
    metric = groups[0]["Metrics"]["UnblendedCost"]
    amount = Decimal(metric["Amount"])
    if metric["Unit"] != "USD" or not amount.is_finite():
        raise ValueError("Cost Explorer returned an invalid billing amount")
    return amount


async def compare_day(
    client: httpx.AsyncClient,
    *,
    tenant: str,
    billing_scope_id: str,
    provider: str,
    provider_scope: str,
    day: date,
    alert_threshold_percent: Decimal = Decimal(0),
) -> dict:
    if not alert_threshold_percent.is_finite() or alert_threshold_percent < 0:
        raise ValueError("Alert threshold must be a finite nonnegative percentage")
    start = datetime.combine(day, time.min, tzinfo=timezone.utc)
    end = start + timedelta(days=1)
    if end > datetime.now(timezone.utc):
        raise ValueError("Supply a completed UTC billing day")
    readers = {"openai": openai_project_cost, "anthropic": anthropic_workspace_cost}
    if provider == "bedrock":

        def read_cost():
            with closing(create_aws_client("ce", region_name="us-east-1")) as cost_client:
                return bedrock_tagged_cost(cost_client, provider_scope, start, end)

        billed = await asyncio.to_thread(read_cost)
    else:
        billed = await readers[provider](client, provider_scope, start, end)
    async with tenant_context(tenant):
        db = await get_database()
        # Boundary: it enters the tenant itself, so there is no caller session to join.
        async with session_scope(db, None) as session:
            count, ledger, delta = (
                await session.execute(
                    text("""
                        WITH day_events AS MATERIALIZED (
                            SELECT id, total_cost_usd FROM llm_usage_events
                            WHERE tenant_name = :tenant AND provider = :provider AND billing_scope_id = :scope
                              AND accounting_contract_version = 1 AND created_at >= :start AND created_at < :end
                        ), totals AS (
                            SELECT count(*) AS events, coalesce(sum(total_cost_usd), 0) + (
                                SELECT coalesce(sum(a.amount_usd), 0) FROM llm_usage_adjustments a
                                JOIN day_events e ON e.id = a.usage_event_id
                            ) AS ledger FROM day_events
                        )
                        SELECT events, ledger, ledger - CAST(:billed AS numeric) FROM totals
                    """),
                    {
                        "tenant": tenant,
                        "scope": billing_scope_id,
                        "provider": provider,
                        "start": start,
                        "end": end,
                        "billed": billed,
                    },
                )
            ).one()
    return {
        "status": "drift" if delta else "matched" if count else "no_activity",
        "alert": abs(Fraction(delta)) * 100 > abs(Fraction(billed)) * Fraction(alert_threshold_percent),
        "alert_threshold_percent": str(alert_threshold_percent),
        "tenant": tenant,
        "day": day.isoformat(),
        "billing_scope_id": billing_scope_id,
        "provider_scope": provider_scope,
        "provider": provider,
        "ledger_events": count,
        "ledger_usd": str(ledger),
        "provider_usd": str(billed),
        "ledger_minus_provider_usd": str(delta),
    }
