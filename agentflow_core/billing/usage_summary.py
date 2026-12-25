"""Closed UTC-day reporting rollups. Workers write; requests only read.

The ledger and its adjustments remain authoritative. A repeatable-read worker
replaces one day's cache and consumes only invalidations visible in that same
snapshot. Inserts committing afterwards leave markers for a subsequent pass.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from psycopg import sql
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.billing.usage_rows import USAGE_ROWS_CTE
from agentflow_core.database.bounded_transaction import TimeoutProfile, apply_profile
from agentflow_core.database.connection import tenant_write_scope

USAGE_SUMMARY_PROJECTION_VERSION = 3


def reporting_source_cte(*, bounded: bool) -> str:
    source = USAGE_ROWS_CTE.replace("usage_rows AS (", "ledger_rows AS MATERIALIZED (")
    # Keep only the recorded identity. Catalog names and conversation ownership can change.
    source = source.replace("        event.conversation_id,\n", "")
    if bounded:
        source = source.replace(
            "adjusted_event.created_at >= :since",
            "adjusted_event.created_at >= :since AND adjusted_event.created_at < :until",
        ).replace("event.created_at >= :since\n", "event.created_at >= :since AND event.created_at < :until\n")
    return source


# Independent grains avoid retaining the user x model x agent Cartesian product.
# Missing recorded agent attribution stays unattributed. Conversation/event IDs
# belong to ledger detail, never to an aggregate key or a reporting-page join.
def _aggregate_select(*, durations: bool = False) -> str:
    timing = (
        """
           , CASE WHEN d.dimension <> 'model' THEN SUM(e.duration_ms) END AS duration_sum_ms
           , CASE WHEN d.dimension <> 'model' THEN COUNT(e.duration_ms) END AS duration_samples
    """
        if durations
        else ""
    )
    return (
        sql.SQL("""
    SELECT (e.created_at AT TIME ZONE 'UTC')::date AS usage_day,
           d.dimension, d.provider, d.model_name, d.user_id, d.principal_type,
           d.agent_id, d.agent_name, d.is_embedding,
           SUM(e.total_cost_usd) AS total_cost_usd,
           SUM(e.input_tokens) AS input_tokens, SUM(e.output_tokens) AS output_tokens,
           SUM(e.cached_tokens) AS cached_tokens, SUM(e.cache_write_tokens) AS cache_write_tokens,
           SUM(e.reasoning_tokens) AS reasoning_tokens, COUNT(*) AS requests,
           COUNT(*) FILTER (WHERE NOT e.success) AS failed_requests,
           COUNT(*) FILTER (WHERE e.is_embedding) AS embedding_requests,
           COALESCE(SUM(e.total_cost_usd) FILTER (WHERE e.is_embedding), 0) AS embedding_cost_usd,
           e.budget_subject_key, e.attribution_subject_key, e.attribution_provider,
           e.attribution_subject_type, e.attribution_subject_id, e.budget_reporting_lineage{timing}
    FROM ledger_rows e
    CROSS JOIN LATERAL (VALUES
        ('total', NULL::text, NULL::text, NULL::text, NULL::text, NULL::text, NULL::text, FALSE),
        ('model', e.provider, e.model_name, NULL, NULL, NULL, NULL, e.is_embedding),
        ('user', NULL, NULL, e.user_id, e.principal_type, NULL, NULL, FALSE),
        ('agent', NULL, NULL, NULL, NULL, e.agent_id, e.agent_name, FALSE)
    ) d(dimension, provider, model_name, user_id, principal_type, agent_id, agent_name, is_embedding)
    WHERE d.dimension <> 'agent' OR NOT e.is_embedding
    GROUP BY (e.created_at AT TIME ZONE 'UTC')::date,
             d.dimension, d.provider, d.model_name, d.user_id, d.principal_type,
             d.agent_id, d.agent_name, d.is_embedding,
             e.budget_subject_key, e.attribution_subject_key, e.attribution_provider,
             e.attribution_subject_type, e.attribution_subject_id, e.budget_reporting_lineage
""")
        .format(timing=sql.SQL(timing))
        .as_string()
    )


DAILY_AGGREGATE_SELECT = _aggregate_select()

DAILY_COLUMNS = """usage_day, dimension, provider, model_name, user_id, principal_type,
    agent_id, agent_name, is_embedding, total_cost_usd,
    input_tokens, output_tokens, cached_tokens, cache_write_tokens, reasoning_tokens,
    requests, failed_requests, embedding_requests, embedding_cost_usd,
    budget_subject_key, attribution_subject_key, attribution_provider,
    attribution_subject_type, attribution_subject_id, budget_reporting_lineage"""


def reporting_windows_cte(*, scope_sql: str = "", include_funder: bool = False) -> str:
    """One read snapshot; never rebuild caches on the request path.

    At most the current and preceding hour may be read raw (one-hour worker
    grace). Missing history or older worker lag returns not-ready, never a
    tenant-history fallback. Scope predicates apply identically to all grains.
    """
    source = reporting_source_cte(bounded=True).replace(":since", "(SELECT tail FROM reporting_window)")
    read_scope = scope_sql
    if scope_sql and include_funder:
        read_scope = f" AND ({scope_sql.removeprefix(' AND ')} OR budget_subject_key = :funder)"
    source = source.replace("AND event.created_at < :until\n", f"AND event.created_at < :until {read_scope}\n")
    source = source.replace("WITH adjustment_totals", ", adjustment_totals")
    return (
        """WITH reporting_window AS MATERIALIZED (
        SELECT GREATEST(:today, CAST(:hour AS timestamptz) - INTERVAL '1 hour',
            COALESCE((SELECT covered_before FROM usage_summary_hour_state
            WHERE tenant_name = :tenant), :hour)) AS tail
    )"""  # noqa: S608  # QRY-5[sql-builder]: `scope_sql`/`read_scope` are caller literal predicates; DAILY_* and the projection version are module constants
        + source
        + f"""
    , coverage AS MATERIALIZED (
        SELECT (
            COALESCE((SELECT covered_before >= (CAST(:today AS timestamptz) AT TIME ZONE 'UTC')::date
                      FROM usage_summary_state WHERE tenant_name = :tenant), FALSE)
            OR NOT EXISTS (SELECT 1 FROM llm_usage_events
                           WHERE tenant_name = :tenant AND created_at < :today LIMIT 1)
        ) AND (
            EXISTS (SELECT 1 FROM usage_summary_hour_state WHERE tenant_name = :tenant
                AND covered_before >= :hour - INTERVAL '1 hour')
            OR NOT EXISTS (SELECT 1 FROM llm_usage_events WHERE tenant_name = :tenant
                AND created_at >= :today AND created_at < :hour LIMIT 1)
        ) AND NOT EXISTS (
            SELECT 1 FROM usage_summary_dirty WHERE tenant_name = :tenant
                AND usage_day >= (CAST(:earliest AS timestamptz) AT TIME ZONE 'UTC')::date
                AND usage_hour < (SELECT tail FROM reporting_window)
        ) AND NOT EXISTS (
            SELECT 1 FROM usage_summary_daily WHERE tenant_name = :tenant
                AND usage_day >= (CAST(:earliest AS timestamptz) AT TIME ZONE 'UTC')::date
                AND usage_day < (CAST(:today AS timestamptz) AT TIME ZONE 'UTC')::date
                AND projection_version <> {USAGE_SUMMARY_PROJECTION_VERSION}
        ) AND NOT EXISTS (
            SELECT 1 FROM usage_summary_hourly WHERE tenant_name = :tenant
                AND usage_hour >= :today AND usage_hour < (SELECT tail FROM reporting_window)
                AND projection_version <> {USAGE_SUMMARY_PROJECTION_VERSION}
        ) AS ready
    ), daily_rows AS MATERIALIZED (
        {DAILY_AGGREGATE_SELECT}
        UNION ALL
        SELECT {DAILY_COLUMNS} FROM usage_summary_daily
        WHERE tenant_name = :tenant AND usage_day >= (CAST(:earliest AS timestamptz) AT TIME ZONE 'UTC')::date
          AND usage_day < (CAST(:today AS timestamptz) AT TIME ZONE 'UTC')::date
          {read_scope}
        UNION ALL
        SELECT {DAILY_COLUMNS} FROM usage_summary_hourly
        WHERE tenant_name = :tenant AND usage_hour >= :today
          AND usage_hour < (SELECT tail FROM reporting_window)
          {read_scope}
    ), reporting_rows AS MATERIALIZED (
        SELECT daily_rows.*, usage_day::timestamp AT TIME ZONE 'UTC' AS created_at
        FROM daily_rows WHERE (SELECT ready FROM coverage) {scope_sql}
    )
    """  # noqa: S608  # QRY-5[sql-builder]: `scope_sql`/`read_scope` are caller literal predicates; DAILY_* and the projection version are module constants
    )


async def refresh_usage_summary_day(
    session: AsyncSession,
    *,
    tenant: str,
    day: date | None = None,
    now: datetime | None = None,
    backfill_durations: bool = False,
) -> date | None:
    """Replace at most one closed day. Caller supplies a fresh transaction.

    One non-blocking lock serializes reporting workers only, never usage writers.
    No historical loop or source-row locks. Each successful transaction publishes
    a complete day, then advances contiguous coverage or repairs a dirty old day.
    """
    await session.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
    # Background work may read a large closed day, but cannot run indefinitely.
    # The reporting HTTP deadline remains independently bounded at 15 seconds.
    await apply_profile(session, TimeoutProfile.REPORTING_SCAN)
    locked = await session.scalar(
        sa.text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"usage-summary:{tenant}"},
    )
    if not locked:
        return None
    today = (now if now is not None else datetime.now(timezone.utc)).astimezone(timezone.utc).date()
    params = {"tenant": tenant, "today": today}
    await session.execute(
        sa.text("""
            INSERT INTO usage_summary_state(tenant_name, covered_before)
            SELECT :tenant, LEAST(COALESCE(
                (SELECT (created_at AT TIME ZONE 'UTC')::date FROM llm_usage_events
                 WHERE tenant_name = :tenant ORDER BY created_at LIMIT 1), :today), :today)
            ON CONFLICT DO NOTHING
        """),
        params,
    )
    covered = await session.scalar(
        sa.text("SELECT covered_before FROM usage_summary_state WHERE tenant_name = :tenant"), params
    )
    if not isinstance(covered, date):
        raise RuntimeError("Daily reporting coverage was not initialized")
    if day is None:
        dirty = await session.scalar(
            sa.text(
                "SELECT MIN(usage_day) FROM usage_summary_dirty WHERE tenant_name = :tenant AND usage_day < :today"
            ),
            params,
        )
        day = min(covered, dirty) if dirty is not None else covered
        obsolete = await session.scalar(
            sa.text("""
            SELECT MIN(usage_day) FROM usage_summary_daily
            WHERE tenant_name = :tenant AND projection_version <> :projection_version
        """),
            {**params, "projection_version": USAGE_SUMMARY_PROJECTION_VERSION},
        )
        if obsolete is not None:
            day = min(day, obsolete)
        if backfill_durations:
            # Explicit maintenance only. A total bucket exists for every populated day.
            legacy_day = await session.scalar(
                sa.text("""
                SELECT MIN(usage_day) FROM usage_summary_daily WHERE tenant_name = :tenant
                    AND dimension = 'total' AND duration_samples IS NULL AND usage_day < :today
            """),
                params,
            )
            if legacy_day is not None:
                day = min(day, legacy_day)
    if day >= today:
        return None
    start = datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc)
    values = {"tenant": tenant, "day": day, "since": start, "until": start + timedelta(days=1)}
    await session.execute(
        sa.text("DELETE FROM usage_summary_daily WHERE tenant_name = :tenant AND usage_day = :day"), values
    )
    await session.execute(
        sa.text(
            reporting_source_cte(bounded=True)  # noqa: S608  # QRY-5[sql-builder]: DAILY_COLUMNS/DAILY_AGGREGATE_SELECT/USAGE_SUMMARY_PROJECTION_VERSION are module constants
            + f"""
            INSERT INTO usage_summary_daily(
                tenant_name, {DAILY_COLUMNS}, duration_sum_ms, duration_samples, projection_version)
            SELECT :tenant, day_rows.*, {USAGE_SUMMARY_PROJECTION_VERSION}
            FROM ({_aggregate_select(durations=True)}) day_rows
        """  # noqa: S608  # QRY-5[sql-builder]: DAILY_COLUMNS/DAILY_AGGREGATE_SELECT/USAGE_SUMMARY_PROJECTION_VERSION are module constants
        ),
        values,
    )
    # Repeatable read is essential: delete only markers whose source writes were
    # visible to the aggregate. A racing commit remains queued, irrespective of
    # its sequence ID or event timestamp.
    await session.execute(
        sa.text("DELETE FROM usage_summary_dirty WHERE tenant_name = :tenant AND usage_day = :day"), values
    )
    # Closed days replace the live-day hour cache atomically. There is no
    # accumulating second copy of historical hours after daily publication.
    await session.execute(
        sa.text("DELETE FROM usage_summary_hourly WHERE tenant_name = :tenant AND usage_day = :day"), values
    )
    if day == covered:
        await session.execute(
            sa.text("UPDATE usage_summary_state SET covered_before = :next WHERE tenant_name = :tenant"),
            {"tenant": tenant, "next": day + timedelta(days=1)},
        )
    return day


async def handle_usage_summary_daily(tenant_id: str, _config: dict) -> dict:
    """Existing tenant scheduler performs one bounded transaction per invocation."""

    # Live-hour work runs first so a large historical backfill cannot starve it. Boundary: each refresh needs its
    # own fresh repeatable-read transaction, so neither can join a caller's.
    async with tenant_write_scope(None) as session:
        hour = await refresh_usage_summary_hour(session, tenant=tenant_id)
    async with tenant_write_scope(None) as session:
        day = await refresh_usage_summary_day(session, tenant=tenant_id)
    return {
        "refreshed_day": day.isoformat() if day is not None else None,
        "refreshed_hour": hour.isoformat() if hour is not None else None,
    }


async def refresh_usage_summary_hour(
    session: AsyncSession, *, tenant: str, now: datetime | None = None
) -> datetime | None:
    """Publish one complete UTC hour in a fresh, caller-owned transaction.

    Historical repairs remain day-sized. Current-day repair markers are consumed
    only from this snapshot, exactly like the daily worker. No event-row locks.
    """
    await session.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
    await apply_profile(session, TimeoutProfile.REPORTING_SCAN)
    if not await session.scalar(
        sa.text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": f"usage-summary:{tenant}"}
    ):
        return None
    current = (now if now is not None else datetime.now(timezone.utc)).astimezone(timezone.utc)
    hour = current.replace(minute=0, second=0, microsecond=0)
    today = hour.replace(hour=0)
    params = {"tenant": tenant, "today": today, "hour": hour}
    await session.execute(
        sa.text("""
        INSERT INTO usage_summary_hour_state(tenant_name, covered_before)
        SELECT :tenant, COALESCE((SELECT date_trunc('hour', created_at, 'UTC')
            FROM llm_usage_events WHERE tenant_name = :tenant AND created_at >= :today
              AND created_at < :hour ORDER BY created_at LIMIT 1), :hour)
        ON CONFLICT (tenant_name) DO UPDATE SET covered_before = GREATEST(
            usage_summary_hour_state.covered_before, :today)
    """),
        params,
    )
    covered = await session.scalar(
        sa.text("SELECT covered_before FROM usage_summary_hour_state WHERE tenant_name = :tenant"), params
    )
    dirty = await session.scalar(
        sa.text("""SELECT MIN(usage_hour) FROM usage_summary_dirty
        WHERE tenant_name = :tenant AND usage_hour >= :today AND usage_hour < :hour"""),
        params,
    )
    target = min(covered, dirty) if dirty is not None else covered
    obsolete = await session.scalar(
        sa.text("""SELECT MIN(usage_hour) FROM usage_summary_hourly
        WHERE tenant_name = :tenant AND usage_hour >= :today AND usage_hour < :hour
          AND projection_version <> :projection_version"""),
        {**params, "projection_version": USAGE_SUMMARY_PROJECTION_VERSION},
    )
    if obsolete is not None:
        target = min(target, obsolete)
    if target >= hour:
        return None
    values = {"tenant": tenant, "since": target, "until": target + timedelta(hours=1)}
    await session.execute(
        sa.text("DELETE FROM usage_summary_hourly WHERE tenant_name = :tenant AND usage_hour = :since"), values
    )
    await session.execute(
        sa.text(
            reporting_source_cte(bounded=True)  # noqa: S608  # QRY-5[sql-builder]: DAILY_COLUMNS/DAILY_AGGREGATE_SELECT/USAGE_SUMMARY_PROJECTION_VERSION are module constants
            + f"""
        INSERT INTO usage_summary_hourly(tenant_name, {DAILY_COLUMNS}, usage_hour, projection_version)
        SELECT :tenant, hourly.*, :since, {USAGE_SUMMARY_PROJECTION_VERSION} FROM ({DAILY_AGGREGATE_SELECT}) hourly
    """  # noqa: S608  # QRY-5[sql-builder]: DAILY_COLUMNS/DAILY_AGGREGATE_SELECT/USAGE_SUMMARY_PROJECTION_VERSION are module constants
        ),
        values,
    )
    await session.execute(
        sa.text("DELETE FROM usage_summary_dirty WHERE tenant_name = :tenant AND usage_hour = :since"), values
    )
    if target == covered:
        await session.execute(
            sa.text("UPDATE usage_summary_hour_state SET covered_before = :until WHERE tenant_name = :tenant"), values
        )
    return target
