"""Canonical reporting rows: immutable charges plus linked adjustments."""


def usage_rows_cte(*, bounded: bool = False) -> str:
    adjusted_until = "AND adjusted_event.created_at < :until" if bounded else ""
    event_until = "AND event.created_at < :until" if bounded else ""
    return f"""
WITH adjustment_totals AS (
    SELECT
        adjustment.usage_event_id,
        SUM(adjustment.amount_usd) AS total_cost_usd
    FROM llm_usage_adjustments adjustment
    JOIN llm_usage_events adjusted_event ON adjusted_event.id = adjustment.usage_event_id
    WHERE adjusted_event.tenant_name = :tenant
      AND adjusted_event.created_at >= :since
      {adjusted_until}
    GROUP BY adjustment.usage_event_id
),
usage_rows AS (
    SELECT
        event.created_at,
        event.user_id,
        event.principal_type,
        event.budget_subject_key,
        event.attribution_subject_key,
        event.attribution_provider,
        event.attribution_subject_type,
        event.attribution_subject_id,
        COALESCE(event.budget_reporting_lineage, '[]'::jsonb) AS budget_reporting_lineage,
        event.agent_id,
        event.agent_name,
        event.conversation_id,
        event.provider,
        event.model_name,
        event.input_tokens,
        event.output_tokens,
        event.cached_tokens,
        event.cache_write_tokens,
        event.reasoning_tokens,
        CASE
            WHEN event.accounting_contract_version = 1
                THEN event.total_cost_usd + COALESCE(adjustments.total_cost_usd, 0)
            ELSE 0::numeric
        END AS total_cost_usd,
        event.duration_ms,
        event.success,
        COALESCE(event.metadata ->> 'operation', '') = 'embedding' AS is_embedding
    FROM llm_usage_events event
    LEFT JOIN adjustment_totals adjustments ON adjustments.usage_event_id = event.id
    WHERE event.tenant_name = :tenant
      AND event.created_at >= :since
      {event_until}
)
"""


USAGE_ROWS_CTE = usage_rows_cte()
