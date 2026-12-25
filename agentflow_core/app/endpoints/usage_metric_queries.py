"""SQL expressions and query batches for usage metrics."""

from __future__ import annotations

from agentflow_core.billing.usage_report_queries import (
    ReportQuery,
    report_query,
)
from agentflow_core.billing.usage_rows import usage_rows_cte
from agentflow_core.execution_contract import (
    EXECUTION_RESPONSE_PART_ID_SUFFIX,
    TERMINAL_OUTCOME_APPROVAL_DENIED,
    TERMINAL_OUTCOME_APPROVAL_TIMEOUT,
    TERMINAL_OUTCOME_QUESTION_TIMEOUT,
)


def _non_success_completed_outcomes_sql() -> str:
    outcomes = (
        TERMINAL_OUTCOME_APPROVAL_DENIED,
        TERMINAL_OUTCOME_APPROVAL_TIMEOUT,
        TERMINAL_OUTCOME_QUESTION_TIMEOUT,
    )
    return ", ".join(f"'{outcome}'" for outcome in outcomes)


def _successful_execution_flag_expr(
    *,
    request_alias: str,
    response_alias: str,
) -> str:
    """Classify executions using the sparse false-result index, without detoasting successful results."""
    req = f"{request_alias}."
    resp = f"{response_alias}."
    outcomes = _non_success_completed_outcomes_sql()
    return f"""CASE
            WHEN COALESCE({req}status, '') = 'completed'
             AND COALESCE(
                    {resp}extra_metadata->>'terminal_outcome',
                    {req}extra_metadata->>'terminal_outcome',
                    ''
                 ) NOT IN ({outcomes})
             AND NOT EXISTS (
                 SELECT 1 FROM conversation_parts unexecuted_response
                 WHERE unexecuted_response.id = {resp}id
                   AND unexecuted_response.output_data->>'executed' = 'false'
             )
            THEN 1 ELSE 0 END"""  # noqa: S608  # QRY-5[sql-builder]: req/resp aliases are literals from callers; outcomes is the fixed _non_success_completed_outcomes_sql() list


def _part_duration_ms_expr(alias: str = "") -> str:
    prefix = f"{alias}." if alias else ""
    return (
        f"COALESCE({prefix}duration_ms::double precision, "
        f"CASE WHEN {prefix}completed_at IS NOT NULL AND {prefix}started_at IS NOT NULL "
        f"THEN GREATEST(EXTRACT(EPOCH FROM ({prefix}completed_at - {prefix}started_at)) * 1000.0, 0.0) "
        "ELSE NULL END)"
    )


def _timestamp_duration_ms_expr(alias: str = "") -> str:
    prefix = f"{alias}." if alias else ""
    return (
        f"CASE WHEN {prefix}completed_at IS NOT NULL AND {prefix}started_at IS NOT NULL "
        f"THEN GREATEST(EXTRACT(EPOCH FROM ({prefix}completed_at - {prefix}started_at)) * 1000.0, 0.0) "
        "ELSE NULL END"
    )


def _tool_call_rows_cte(*, bounded: bool = False) -> str:
    until = "AND req.started_at < :history_until" if bounded else ""
    return f"""
        tool_call_rows AS (
            SELECT
                COALESCE(NULLIF(req.tool_name, ''), 'Unknown') AS tool_name,
                req.status,
                {_part_duration_ms_expr("req")} AS duration_ms,
                req.started_at,
                CASE WHEN COALESCE(req.status, '') = 'failed' THEN 1 ELSE 0 END AS is_failed,
                {_successful_execution_flag_expr(request_alias="req", response_alias="resp")} AS is_successful
            FROM conversation_parts req
            LEFT JOIN conversation_parts resp
              ON resp.id = req.id || '{EXECUTION_RESPONSE_PART_ID_SUFFIX}'
             AND resp.conversation_id = req.conversation_id
            WHERE req.part_type = 'tool_request'
              AND req.started_at >= :history_since
              {until}
        )"""  # noqa: S608  # QRY-5[sql-builder]: until is one of two fixed clauses chosen by `bounded`; other parts are in-module expression helpers


def _sub_agent_calls_cte(*, bounded: bool = False) -> str:
    until = "AND cp.started_at < :history_until" if bounded else ""
    return f"""
        sub_agent_calls AS (
            SELECT
                cp.id,
                cp.conversation_id,
                cp.call_id,
                cp.tool_name,
                cp.status,
                {_part_duration_ms_expr("cp")} AS duration_ms,
                cp.started_at,
                CASE WHEN COALESCE(cp.status, '') = 'failed' THEN 1 ELSE 0 END AS is_failed,
                {_successful_execution_flag_expr(request_alias="cp", response_alias="resp")} AS is_successful
            FROM conversation_parts cp
            LEFT JOIN conversation_parts resp
              ON resp.id = cp.id || '{EXECUTION_RESPONSE_PART_ID_SUFFIX}'
             AND resp.conversation_id = cp.conversation_id
            WHERE cp.part_type = 'sub_agent_request'
              AND cp.started_at >= :history_since
              {until}
        )"""  # noqa: S608  # QRY-5[sql-builder]: until is one of two fixed clauses chosen by `bounded`; other parts are in-module expression helpers


def _sub_agent_tool_counts_cte() -> str:
    return """
        sub_agent_tool_counts AS (
            SELECT
                sa.id AS sub_agent_part_id,
                COUNT(tool_part.id) AS tool_calls
            FROM sub_agent_calls sa
            LEFT JOIN conversation_parts tool_part
                ON tool_part.part_type = 'tool_request'
               AND tool_part.conversation_id = sa.conversation_id
               AND tool_part.parent_call_id = sa.call_id
            GROUP BY sa.id
        )"""


def _sub_agent_step_breakdown_ctes() -> str:
    return f"""
        sub_agent_child_durations AS (
            SELECT
                sa.id AS sub_agent_part_id,
                child.part_type,
                {_part_duration_ms_expr("child")} AS duration_ms
            FROM sub_agent_calls sa
            JOIN conversation_parts child
                ON child.conversation_id = sa.conversation_id
               AND child.parent_call_id = sa.call_id
               AND child.part_type IN ('agent_reasoning', 'agent_text', 'tool_request')
        ),
        sub_agent_step_breakdown AS (
            SELECT
                sa.id AS sub_agent_part_id,
                SUM(sacd.duration_ms) FILTER (
                    WHERE sacd.part_type = 'agent_reasoning'
                      AND sacd.duration_ms IS NOT NULL
                ) AS reasoning_duration_ms,
                SUM(sacd.duration_ms) FILTER (
                    WHERE sacd.part_type = 'agent_text'
                      AND sacd.duration_ms IS NOT NULL
                ) AS response_duration_ms,
                SUM(sacd.duration_ms) FILTER (
                    WHERE sacd.part_type = 'tool_request'
                      AND sacd.duration_ms IS NOT NULL
                ) AS nested_tool_duration_ms
            FROM sub_agent_calls sa
            LEFT JOIN sub_agent_child_durations sacd ON sacd.sub_agent_part_id = sa.id
            GROUP BY sa.id
        )"""  # noqa: S608  # QRY-5[sql-builder]: only _part_duration_ms_expr("child"), a fixed expression helper, is interpolated


def _usage_comparison_queries() -> dict[str, ReportQuery]:
    usage_rows = usage_rows_cte(bounded=True)
    usage_totals_sql = report_query(
        f"""{usage_rows}
        SELECT
            COUNT(*) AS requests,
            COALESCE(SUM(CASE WHEN success = FALSE THEN 1 ELSE 0 END), 0) AS failed_requests,
            COALESCE(SUM(input_tokens), 0) AS input_tokens,
            COALESCE(SUM(output_tokens), 0) AS output_tokens,
            COALESCE(SUM(cached_tokens), 0) AS cached_tokens,
            COALESCE(SUM(cache_write_tokens), 0) AS cache_write_tokens,
            COUNT(*) FILTER (WHERE is_embedding) AS embedding_requests,
            COALESCE(SUM(total_cost_usd) FILTER (WHERE is_embedding), 0) AS embedding_cost_usd,
            AVG(duration_ms) FILTER (WHERE duration_ms IS NOT NULL) AS avg_request_duration_ms,
            percentile_cont(0.50) WITHIN GROUP (ORDER BY duration_ms)
                FILTER (WHERE duration_ms IS NOT NULL) AS p50_request_duration_ms,
            percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms)
                FILTER (WHERE duration_ms IS NOT NULL) AS p95_request_duration_ms
        FROM usage_rows
        """  # noqa: S608  # QRY-5[sql-builder]: usage_rows is the fixed usage_rows_cte(bounded=True) CTE text
    )
    return {"usage_totals": usage_totals_sql, **_usage_operational_total_queries(bounded=True)}


def _usage_operational_total_queries(*, bounded: bool = False) -> dict[str, ReportQuery]:
    usage_rows = usage_rows_cte(bounded=bounded)
    conversation_until = "AND created_at < :history_until" if bounded else ""
    run_until = "AND cr.started_at < :history_until" if bounded else ""
    part_until = "AND cp.started_at < :history_until" if bounded else ""
    conversation_run_duration_ms = _timestamp_duration_ms_expr("cr")
    conversation_part_duration_ms = _part_duration_ms_expr("cp")
    conversation_activity_sql = report_query(
        f"""{usage_rows}
        SELECT COUNT(DISTINCT user_id) AS active_users,
               COUNT(*) FILTER (WHERE is_conversation) AS conversations
        FROM (
            SELECT user_id, FALSE AS is_conversation
            FROM usage_rows
            WHERE user_id IS NOT NULL
              AND principal_type = 'human'
            GROUP BY user_id

            UNION ALL

            SELECT owner_user_id AS user_id, TRUE AS is_conversation
            FROM conversations
            WHERE created_at >= :history_since {conversation_until}
        ) activity_rows
        """  # noqa: S608  # QRY-5[sql-builder]: usage_rows is fixed CTE text; conversation_until is one of two literal clauses chosen by `bounded`
    )
    tool_totals_sql = report_query(
        f"""
        WITH {_tool_call_rows_cte(bounded=bounded)}
        SELECT
            COUNT(*) AS tool_calls,
            COALESCE(SUM(is_failed), 0) AS failed_tool_calls,
            COALESCE(SUM(is_successful), 0) AS successful_tool_calls,
            AVG(duration_ms) FILTER (WHERE duration_ms IS NOT NULL) AS avg_tool_duration_ms,
            percentile_cont(0.50) WITHIN GROUP (ORDER BY duration_ms)
                FILTER (WHERE duration_ms IS NOT NULL) AS p50_tool_duration_ms,
            percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms)
                FILTER (WHERE duration_ms IS NOT NULL) AS p95_tool_duration_ms
        FROM tool_call_rows
        """  # noqa: S608  # QRY-5[sql-builder]: only the _tool_call_rows_cte() helper's fixed CTE text is interpolated
    )
    latency_totals_sql = _latency_totals_query(
        conversation_run_duration_ms=conversation_run_duration_ms,
        run_until=run_until,
        conversation_part_duration_ms=conversation_part_duration_ms,
        part_until=part_until,
        bounded=bounded,
    )
    return {
        "conversation_activity": conversation_activity_sql,
        "tool_totals": tool_totals_sql,
        "latency_totals": latency_totals_sql,
    }


def _latency_totals_query(
    *, conversation_run_duration_ms, run_until, conversation_part_duration_ms, part_until, bounded: bool
) -> ReportQuery:
    latency_totals_sql = report_query(
        f"""
        WITH main_agent_run_durations AS (
            SELECT {conversation_run_duration_ms} AS duration_ms
            FROM conversation_runs cr
            WHERE cr.started_at >= :history_since {run_until}
              AND cr.completed_at IS NOT NULL
        ),
        -- Separate row sets let each branch use its covering partial index.
        main_agent_parts AS (
            SELECT cp.part_type, {conversation_part_duration_ms} AS duration_ms
            FROM conversation_parts cp
            WHERE cp.started_at >= :history_since {part_until}
              AND cp.completed_at IS NOT NULL
              AND cp.part_type IN ('agent_reasoning', 'agent_text')
              AND cp.parent_call_id IS NULL

            UNION ALL

            SELECT cp.part_type, {conversation_part_duration_ms} AS duration_ms
            FROM (
                SELECT 'tool_request' AS part_type, started_at, completed_at, duration_ms,
                       conversation_id, parent_call_id
                FROM conversation_parts req
                WHERE req.part_type = 'tool_request'
                UNION ALL
                SELECT 'sub_agent_request' AS part_type, started_at, completed_at, duration_ms,
                       conversation_id, parent_call_id
                FROM conversation_parts req
                WHERE req.part_type = 'sub_agent_request'
            ) cp
            WHERE cp.started_at >= :history_since {part_until}
              AND cp.completed_at IS NOT NULL
              AND (
                  cp.parent_call_id IS NULL
                  OR NOT EXISTS (
                      SELECT 1 FROM conversation_parts sa_lookup
                      WHERE sa_lookup.part_type = 'sub_agent_request'
                        AND sa_lookup.conversation_id = cp.conversation_id
                        AND sa_lookup.call_id = cp.parent_call_id
                        AND sa_lookup.call_id IS NOT NULL
                  )
              )
        ),
{_sub_agent_calls_cte(bounded=bounded)},
{_sub_agent_tool_counts_cte()},
{_sub_agent_step_breakdown_ctes()},
        sub_agent_totals AS (
            SELECT
                COUNT(*) AS sub_agent_calls,
                COALESCE(SUM(sa.is_failed), 0) AS failed_sub_agent_calls,
                COALESCE(SUM(sa.is_successful), 0) AS successful_sub_agent_calls,
                AVG(sa.duration_ms) FILTER (WHERE sa.duration_ms IS NOT NULL) AS avg_sub_agent_duration_ms,
                percentile_cont(0.50) WITHIN GROUP (ORDER BY sa.duration_ms)
                    FILTER (WHERE sa.duration_ms IS NOT NULL) AS p50_sub_agent_duration_ms,
                percentile_cont(0.95) WITHIN GROUP (ORDER BY sa.duration_ms)
                    FILTER (WHERE sa.duration_ms IS NOT NULL) AS p95_sub_agent_duration_ms,
                AVG(stc.tool_calls::float) AS avg_tool_calls_per_sub_agent_call
            FROM sub_agent_calls sa
            LEFT JOIN sub_agent_tool_counts stc ON stc.sub_agent_part_id = sa.id
        ),
        main_agent_run_totals AS (
            SELECT
                AVG(duration_ms) FILTER (
                    WHERE duration_ms IS NOT NULL
                ) AS avg_main_agent_run_duration_ms,
                percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms)
                    FILTER (WHERE duration_ms IS NOT NULL) AS p95_main_agent_run_duration_ms
            FROM main_agent_run_durations
        ),
        main_agent_step_totals AS (
            SELECT
                AVG(duration_ms) FILTER (
                    WHERE part_type = 'agent_reasoning'
                      AND duration_ms IS NOT NULL
                ) AS avg_main_agent_reasoning_duration_ms,
                percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms)
                    FILTER (
                        WHERE part_type = 'agent_reasoning'
                          AND duration_ms IS NOT NULL
                    ) AS p95_main_agent_reasoning_duration_ms,
                AVG(duration_ms) FILTER (
                    WHERE part_type = 'agent_text'
                      AND duration_ms IS NOT NULL
                ) AS avg_main_agent_response_duration_ms,
                percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms)
                    FILTER (
                        WHERE part_type = 'agent_text'
                          AND duration_ms IS NOT NULL
                    ) AS p95_main_agent_response_duration_ms,
                AVG(duration_ms) FILTER (
                    WHERE part_type = 'tool_request'
                      AND duration_ms IS NOT NULL
                ) AS avg_main_agent_direct_tool_duration_ms,
                percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms)
                    FILTER (
                        WHERE part_type = 'tool_request'
                          AND duration_ms IS NOT NULL
                    ) AS p95_main_agent_direct_tool_duration_ms,
                AVG(duration_ms) FILTER (
                    WHERE part_type = 'sub_agent_request'
                      AND duration_ms IS NOT NULL
                ) AS avg_main_agent_sub_agent_duration_ms,
                percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms)
                    FILTER (
                        WHERE part_type = 'sub_agent_request'
                          AND duration_ms IS NOT NULL
                    ) AS p95_main_agent_sub_agent_duration_ms
            FROM main_agent_parts
        ),
        sub_agent_step_totals AS (
            SELECT
                AVG(reasoning_duration_ms) FILTER (
                    WHERE reasoning_duration_ms IS NOT NULL
                ) AS avg_sub_agent_reasoning_duration_ms,
                percentile_cont(0.95) WITHIN GROUP (ORDER BY reasoning_duration_ms)
                    FILTER (WHERE reasoning_duration_ms IS NOT NULL) AS p95_sub_agent_reasoning_duration_ms,
                AVG(response_duration_ms) FILTER (
                    WHERE response_duration_ms IS NOT NULL
                ) AS avg_sub_agent_response_duration_ms,
                percentile_cont(0.95) WITHIN GROUP (ORDER BY response_duration_ms)
                    FILTER (WHERE response_duration_ms IS NOT NULL) AS p95_sub_agent_response_duration_ms,
                AVG(nested_tool_duration_ms) FILTER (
                    WHERE nested_tool_duration_ms IS NOT NULL
                ) AS avg_sub_agent_nested_tool_duration_ms,
                percentile_cont(0.95) WITHIN GROUP (ORDER BY nested_tool_duration_ms)
                    FILTER (WHERE nested_tool_duration_ms IS NOT NULL) AS p95_sub_agent_nested_tool_duration_ms
            FROM sub_agent_step_breakdown
        )
        SELECT *
        FROM sub_agent_totals
        CROSS JOIN main_agent_run_totals
        CROSS JOIN main_agent_step_totals
        CROSS JOIN sub_agent_step_totals
        """  # noqa: S608  # QRY-5[sql-builder]: duration exprs come from fixed helpers; run_until/part_until are literal clauses chosen by `bounded`
    )
    return latency_totals_sql
