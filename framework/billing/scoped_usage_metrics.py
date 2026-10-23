"""Apply one authorized reporting scope to every operational metrics query."""

from __future__ import annotations

from typing import Literal

import sqlalchemy as sa

from framework.billing.scoped_usage_summary import reporting_scope_predicate
from framework.budget.context import BudgetContext
from framework.extensions.budget_context import BudgetReportingEntitlement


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
    """
    scoped = []
    for name, statement, params, mode in specs:
        sql = str(statement).lstrip()
        tail = f", {sql[5:]}" if sql.startswith("WITH ") else f" {sql}"
        scoped.append((name, sa.text(f"WITH {sources}{tail}"), {**params, **scope_params}, mode))
    return scoped
