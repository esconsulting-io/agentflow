"""Reuse only a contiguous, clean prefix of published UTC days.

The aggregate and the ledger tail are selected in the same SQL snapshot.
Old workers, dirty days and absent coverage keep their original ledger semantics.
"""

from typing import Literal, LiteralString

from psycopg import sql
import sqlalchemy as sa

from agentflow_core.billing.usage_summary import USAGE_SUMMARY_PROJECTION_VERSION


def metrics_rollup_window(*, durations: bool = False) -> sql.Composed:
    # Each worker replaces a whole UTC day atomically, including a total for every nonempty day.
    legacy = " OR duration_samples IS NULL" if durations else ""
    return sql.SQL("""
        metrics_window AS MATERIALIZED (
            SELECT GREATEST(:since, LEAST(
                COALESCE((SELECT covered_before FROM usage_summary_state WHERE tenant_name = :tenant),
                    (CAST(:since AS timestamptz) AT TIME ZONE 'UTC')::date),
                (CURRENT_TIMESTAMP AT TIME ZONE 'UTC')::date,
                (SELECT MIN(usage_day) FROM usage_summary_dirty WHERE tenant_name = :tenant
                    AND usage_day >= (CAST(:since AS timestamptz) AT TIME ZONE 'UTC')::date),
                (SELECT MIN(usage_day) FROM usage_summary_daily WHERE tenant_name = :tenant
                    AND dimension = 'total' AND usage_day >= (CAST(:since AS timestamptz) AT TIME ZONE 'UTC')::date
                    AND (projection_version <> {version}{legacy}))
            )::timestamp AT TIME ZONE 'UTC') AS tail
        )
    """).format(version=USAGE_SUMMARY_PROJECTION_VERSION, legacy=sql.SQL(legacy))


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


def duration_breakdown(dimension: Literal["total", "user", "agent"], scope: LiteralString) -> sa.TextClause:
    """Combine additive measures at their original grain, then compute the weighted mean."""
    breakdowns: dict[str, tuple[LiteralString, LiteralString, LiteralString]] = {
        "total": ("to_char(usage_day, 'YYYY-MM-DD') AS day", "usage_day", "usage_day"),
        "user": (
            """user_id, CASE WHEN MIN(COALESCE(principal_type, 'unknown')) = MAX(COALESCE(principal_type, 'unknown'))
               THEN MAX(COALESCE(principal_type, 'unknown')) ELSE 'mixed' END AS principal_type""",
            "COALESCE(user_id, principal_type), user_id",
            "requests DESC LIMIT :top_limit",
        ),
        "agent": (
            "agent_id, MAX(agent_name) AS agent_name",
            "agent_id, COALESCE(agent_id, agent_name, 'unattributed')",
            "requests DESC",
        ),
    }
    identity, group, ordering = breakdowns[dimension]
    group_keys: dict[str, tuple[LiteralString, LiteralString]] = {
        "total": ("usage_day", "(created_at AT TIME ZONE 'UTC')::date AS usage_day"),
        "user": ("user_id, principal_type", "user_id, principal_type"),
        "agent": ("agent_id, agent_name", "agent_id, agent_name"),
    }
    keys, ledger_keys = group_keys[dimension]
    # Use the sparse embedding ID index, keeping wide metadata out of the event scan.
    exclude_embeddings = (
        """
        AND NOT EXISTS (SELECT 1 FROM llm_usage_events embedding
            WHERE embedding.id = event.id AND embedding.tenant_name = :tenant
              AND embedding.created_at >= (SELECT tail FROM metrics_window)
              AND COALESCE(embedding.metadata ->> 'operation', '') = 'embedding')
    """
        if dimension == "agent"
        else ""
    )
    statement = sql.SQL("""
        WITH {window}, measures AS (
            SELECT {keys}, requests, failed_requests, input_tokens, output_tokens, duration_sum_ms, duration_samples
            FROM usage_summary_daily
            WHERE tenant_name = :tenant AND dimension = {dimension}
              AND usage_day >= (CAST(:since AS timestamptz) AT TIME ZONE 'UTC')::date
              AND usage_day < ((SELECT tail FROM metrics_window) AT TIME ZONE 'UTC')::date {scope}
            UNION ALL
            SELECT {ledger_keys}, COUNT(*), COUNT(*) FILTER (WHERE success = FALSE),
                   SUM(input_tokens), SUM(output_tokens), SUM(duration_ms), COUNT(duration_ms)
            FROM llm_usage_events event
            WHERE tenant_name = :tenant AND created_at >= (SELECT tail FROM metrics_window) {exclude_embeddings}
            GROUP BY {keys}
        )
        SELECT {identity}, SUM(requests) AS requests, SUM(failed_requests) AS failed_requests,
               COALESCE(SUM(input_tokens), 0) AS input_tokens, COALESCE(SUM(output_tokens), 0) AS output_tokens,
               SUM(duration_sum_ms) / NULLIF(SUM(duration_samples), 0) AS avg_request_duration_ms
        FROM measures GROUP BY {group} ORDER BY {ordering}
    """).format(
        window=metrics_rollup_window(durations=True),
        dimension=dimension,
        scope=sql.SQL(scope),
        keys=sql.SQL(keys),
        ledger_keys=sql.SQL(ledger_keys),
        exclude_embeddings=sql.SQL(exclude_embeddings),
        identity=sql.SQL(identity),
        group=sql.SQL(group),
        ordering=sql.SQL(ordering),
    )
    return sa.text(statement.as_string())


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
