"""Canonical reporting rows: immutable charges plus linked adjustments.

Embedding membership uses a partial ID index, keeping wide event metadata off
the reporting read path so the scalar projection can use a covering index.
"""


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
        embedding_event.id IS NOT NULL AS is_embedding
    FROM llm_usage_events event
    LEFT JOIN adjustment_totals adjustments ON adjustments.usage_event_id = event.id
    LEFT JOIN (
        SELECT id FROM llm_usage_events event
        WHERE event.tenant_name = :tenant
          AND event.created_at >= :since
          {event_until}
          AND COALESCE(event.metadata ->> 'operation', '') = 'embedding'
    ) embedding_event ON embedding_event.id = event.id
    WHERE event.tenant_name = :tenant
      AND event.created_at >= :since
      {event_until}
)
"""  # noqa: S608  # QRY-5[literal-fragment]: `adjusted_until`/`event_until` are literals picked by the `bounded` bool; the bound binds as :until


USAGE_ROWS_CTE = usage_rows_cte()
