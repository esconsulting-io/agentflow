"""Apply one authorized reporting scope to every operational metrics query."""

from __future__ import annotations

from typing import Literal

import sqlalchemy as sa

from agentflow_core.billing.scoped_usage_summary import reporting_scope_predicate
from agentflow_core.budget.contributions import BudgetReportingEntitlement
from agentflow_core.plugins.budget_context import BudgetContext

# A request part contributes once to each reporting dimension. PostgreSQL can
# populate all four groups from one scan of the authorized conversation parts.
EXECUTION_ACTIVITY = sa.text("""
    WITH activity AS (
        SELECT c.owner_user_id, c.agent_id, cp.part_type, cp.status,
               cp.started_at::date AS activity_day,
               EXTRACT(DOW FROM cp.started_at)::int AS day_of_week,
               EXTRACT(HOUR FROM cp.started_at)::int AS hour_utc
        FROM conversation_parts cp
        JOIN conversations c ON c.id = cp.conversation_id
        WHERE cp.part_type IN ('tool_request', 'sub_agent_request')
          AND cp.started_at >= :history_since
    ), grouped AS (
        SELECT CASE WHEN GROUPING(owner_user_id) = 0 THEN 'user'
                    WHEN GROUPING(agent_id) = 0 THEN 'agent'
                    WHEN GROUPING(activity_day) = 0 THEN 'day' ELSE 'heatmap' END AS dimension,
               owner_user_id AS user_id, agent_id, to_char(activity_day, 'YYYY-MM-DD') AS day, day_of_week, hour_utc,
               COUNT(*) FILTER (WHERE part_type = 'tool_request') AS tool_calls,
               COUNT(*) FILTER (WHERE part_type = 'tool_request' AND status = 'failed') AS failed_tool_calls,
               COUNT(*) FILTER (WHERE part_type = 'sub_agent_request') AS sub_agent_calls,
               COUNT(*) FILTER (WHERE part_type = 'sub_agent_request' AND status = 'failed') AS failed_sub_agent_calls
        FROM activity
        GROUP BY GROUPING SETS ((owner_user_id), (agent_id), (activity_day), (day_of_week, hour_utc))
        HAVING GROUPING(owner_user_id) = 1 OR owner_user_id IS NOT NULL
    )
    SELECT grouped.*, agents.name AS agent_name
    FROM grouped LEFT JOIN agents ON agents.id = grouped.agent_id
""")


CONVERSATION_BREAKDOWNS = sa.text("""
    WITH grouped AS (
        SELECT CASE WHEN GROUPING(created_at::date) = 0 THEN 'day'
                    WHEN GROUPING(owner_user_id) = 0 THEN 'user' ELSE 'agent' END AS dimension,
               to_char(created_at::date, 'YYYY-MM-DD') AS day, owner_user_id AS user_id, agent_id,
               COUNT(*) AS conversations
        FROM conversations
        WHERE created_at >= :history_since
        GROUP BY GROUPING SETS ((created_at::date), (owner_user_id), (agent_id))
        HAVING GROUPING(owner_user_id) = 1 OR owner_user_id IS NOT NULL
    )
    SELECT grouped.*, agents.name AS agent_name
    FROM grouped LEFT JOIN agents ON agents.id = grouped.agent_id
""")


FEEDBACK_BREAKDOWNS = sa.text("""
    WITH feedback_rows AS (
        SELECT to_char(cp.feedback_updated_at, 'YYYY-MM-DD') AS day,
               c.owner_user_id AS user_id, c.agent_id, cp.feedback
        FROM conversation_parts cp
        JOIN conversations c ON c.id = cp.conversation_id
        WHERE cp.part_type = 'agent_text' AND cp.parent_call_id IS NULL
          AND cp.feedback IS NOT NULL AND cp.feedback_updated_at >= :history_since
    ), grouped AS (
        SELECT CASE WHEN GROUPING(day) = 0 THEN 'day'
                    WHEN GROUPING(user_id) = 0 THEN 'user' ELSE 'agent' END AS dimension,
               day, user_id, agent_id,
               COUNT(*) FILTER (WHERE feedback = 'thumbs_up') AS feedback_thumbs_up,
               COUNT(*) FILTER (WHERE feedback = 'thumbs_down') AS feedback_thumbs_down
        FROM feedback_rows
        GROUP BY GROUPING SETS ((day), (user_id), (agent_id))
        HAVING GROUPING(user_id) = 1 OR user_id IS NOT NULL
    )
    SELECT grouped.*, agents.name AS agent_name
    FROM grouped LEFT JOIN agents ON agents.id = grouped.agent_id
""")


def scope_usage_metrics_queries(
    specs: list[tuple[str, sa.TextClause, dict[str, object], Literal["one", "all"]]],
    entitlement: BudgetReportingEntitlement,
    context: BudgetContext,
) -> list[tuple[str, sa.TextClause, dict[str, object], Literal["one", "all"]]]:
    if entitlement.mode == "all":
        return specs
    predicate, scope_params = reporting_scope_predicate(entitlement, context)
    scope_params["conversation_partitions"] = list(entitlement.conversation_scope_partition_keys)
    # Non-recursive CTEs read the base tables of the same name. All downstream
    # totals, breakdowns, latency joins and heatmaps then read the same scope.
    sources = f"""
        reporting_ledger_source AS NOT MATERIALIZED (
            SELECT * FROM llm_usage_events
            WHERE tenant_name = :tenant
        ),
        llm_usage_events AS NOT MATERIALIZED (
            SELECT * FROM reporting_ledger_source WHERE TRUE {predicate}
        ),
        legacy_conversation_ownership AS MATERIALIZED (
            SELECT conversation_id
            FROM reporting_ledger_source
            WHERE conversation_id IS NOT NULL
            GROUP BY conversation_id
            HAVING bool_and(COALESCE((TRUE {predicate}), FALSE))
        ),
        conversations AS NOT MATERIALIZED (
            SELECT c.* FROM conversations c
            LEFT JOIN legacy_conversation_ownership ownership ON ownership.conversation_id = c.id
            WHERE c.scope_partition_key = ANY(CAST(:conversation_partitions AS text[]))
               OR (c.scope_partition_key IS NULL AND ownership.conversation_id IS NOT NULL)
        ),
        conversation_parts AS NOT MATERIALIZED (
            SELECT * FROM conversation_parts
            WHERE conversation_id IN (SELECT id FROM conversations)
        ),
        conversation_runs AS NOT MATERIALIZED (
            SELECT * FROM conversation_runs
            WHERE conversation_id IN (SELECT id FROM conversations)
        )
    """  # noqa: S608  # QRY-5[sql-builder]: `predicate` comes from reporting_scope_predicate (literal filters; keys bind via scope_params)
    scoped = []
    for name, statement, params, mode in specs:
        sql = str(statement).lstrip()
        tail = f", {sql[5:]}" if sql.startswith("WITH ") else f" {sql}"
        # allow[QRY-5/formatted-sql:sql-builder]: `specs` are in-code TextClauses; `sources` wraps the literal predicate
        scoped.append((name, sa.text(f"WITH {sources}{tail}"), {**params, **scope_params}, mode))
    return scoped
