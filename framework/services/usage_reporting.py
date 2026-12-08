"""Read-only usage projections over recorded ledger attribution."""


def agent_usage_select(extra_select: str, order_by: str) -> str:
    """Group agent spend by its recorded identity, never today's mutable catalog.

    Name-only history remains a separate historical bucket: a current agent with
    that name is not evidence that it made the request. Unattributed utility
    work also cannot inherit an agent from the conversation it happened to use.
    Embedding spend stays in provider totals, outside this agent breakdown.
    """
    return f"""
        SELECT
            usage_rows.agent_id,
            MAX(usage_rows.agent_name) AS agent_name,
            {extra_select}
        FROM usage_rows
        WHERE NOT usage_rows.is_embedding
        GROUP BY
            usage_rows.agent_id,
            COALESCE(usage_rows.agent_id, usage_rows.agent_name, 'unattributed')
        ORDER BY {order_by}
        """  # noqa: S608  # QRY-5[sql-builder]: callers pass fixed select-list and ORDER BY literals, never request values
