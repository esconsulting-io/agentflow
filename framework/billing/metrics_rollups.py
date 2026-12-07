"""Reuse only a contiguous, clean prefix of published UTC days.

The aggregate and the ledger tail are selected in the same SQL snapshot.
Old workers, dirty days and absent coverage keep their original ledger semantics.
"""

from typing import LiteralString

from psycopg import sql
import sqlalchemy as sa

from framework.billing.usage_summary import USAGE_SUMMARY_PROJECTION_VERSION


def metrics_rollup_window() -> sql.Composed:
    return sql.SQL("""
        metrics_window AS MATERIALIZED (
            SELECT GREATEST(:since, LEAST(
                COALESCE((SELECT covered_before FROM usage_summary_state WHERE tenant_name = :tenant),
                    (CAST(:since AS timestamptz) AT TIME ZONE 'UTC')::date),
                (CURRENT_TIMESTAMP AT TIME ZONE 'UTC')::date,
                (SELECT MIN(usage_day) FROM usage_summary_dirty WHERE tenant_name = :tenant
                    AND usage_day >= (CAST(:since AS timestamptz) AT TIME ZONE 'UTC')::date),
                (SELECT MIN(usage_day) FROM usage_summary_daily WHERE tenant_name = :tenant
                    AND usage_day >= (CAST(:since AS timestamptz) AT TIME ZONE 'UTC')::date
                    AND projection_version <> {version})
            )::timestamp AT TIME ZONE 'UTC') AS tail
        )
    """).format(version=USAGE_SUMMARY_PROJECTION_VERSION)


def model_days_cte(scope: LiteralString) -> str:
    """The caller scopes the ledger via its metrics CTE; scope the cache identically."""
    return (
        sql.SQL("""
        {window},
        model_days AS MATERIALIZED (
            SELECT provider, model_name AS model, to_char(usage_day, 'YYYY-MM-DD') AS day,
                   SUM(requests)::bigint AS count
            FROM usage_summary_daily
            WHERE tenant_name = :tenant AND dimension = 'model'
              AND usage_day >= (CAST(:since AS timestamptz) AT TIME ZONE 'UTC')::date
              AND usage_day < ((SELECT tail FROM metrics_window) AT TIME ZONE 'UTC')::date {scope}
            GROUP BY provider, model_name, usage_day
            UNION ALL
            SELECT provider, model_name AS model, to_char(created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD') AS day,
                   COUNT(*) AS count
            FROM llm_usage_events
            WHERE tenant_name = :tenant AND created_at >= (SELECT tail FROM metrics_window)
            GROUP BY provider, model_name, day
        )
    """)
        .format(window=metrics_rollup_window(), scope=sql.SQL(scope))
        .as_string()
    )


def active_users_by_day(scope: LiteralString) -> sa.TextClause:
    """Deduplicate human ledger identities and conversation owners per UTC day."""
    statement = sql.SQL("""WITH {window}
        SELECT day, COUNT(DISTINCT user_id) AS active_users
        FROM (
            SELECT
                to_char(date_trunc('day', created_at AT TIME ZONE 'UTC'), 'YYYY-MM-DD') AS day,
                user_id
            FROM llm_usage_events
            WHERE tenant_name = :tenant AND created_at >= (SELECT tail FROM metrics_window)
              AND user_id IS NOT NULL
              AND principal_type = 'human'
            GROUP BY 1, 2

            UNION ALL

            SELECT to_char(usage_day, 'YYYY-MM-DD') AS day, user_id
            FROM usage_summary_daily
            WHERE tenant_name = :tenant AND dimension = 'user' AND principal_type = 'human'
              AND user_id IS NOT NULL
              AND usage_day >= (CAST(:since AS timestamptz) AT TIME ZONE 'UTC')::date
              AND usage_day < ((SELECT tail FROM metrics_window) AT TIME ZONE 'UTC')::date {scope}
            GROUP BY 1, 2

            UNION ALL

            SELECT
                to_char(date_trunc('day', created_at), 'YYYY-MM-DD') AS day,
                owner_user_id AS user_id
            FROM conversations
            WHERE owner_user_id IS NOT NULL
              AND created_at >= :history_since
            GROUP BY 1, 2
        ) active_user_rows
        GROUP BY day
        ORDER BY day ASC
        """).format(window=metrics_rollup_window(), scope=sql.SQL(scope))
    return sa.text(statement.as_string())
