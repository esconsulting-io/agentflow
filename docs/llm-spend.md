# Where LLM spend is stored

LLM spend lives in several tables. Exactly one is the source of truth; every other one is a cache, a projection
or an in-flight copy that can be rebuilt from it. When two disagree, the ledger wins.

## The source of truth: `llm_usage_events`

`llm_usage_events` is the ledger: one row per provider call, written once by the `record_llm_usage` outbox
handler (`agentflow_core/usage_contracts/llm_usage_outbox.py`) with `ON CONFLICT (usage_event_key) DO NOTHING`. Its cost
columns (`input_cost_usd`, `output_cost_usd`, `cached_cost_usd`, `cache_write_cost_usd`, `total_cost_usd`) are
unconstrained `NUMERIC` (revision 0211). `tenant_name`, `created_at`, `total_cost_usd`, `user_id` and
`principal_type` are immutable once inserted (`llm_usage_events_inputs_immutable`, revision 0472).

Corrections never rewrite a ledger row. They are appended to `llm_usage_adjustments` (checked by
`llm_usage_adjustments_validate`: current accounting contract, not a budgeted event, effective cost never negative),
and the **settled** cost of
a call is `llm_usage_events.total_cost_usd + SUM(llm_usage_adjustments.amount_usd)`
(`agentflow_core/billing/conversation_spend.py`).

Anything that reports or enforces spend reads the ledger (plus adjustments), or one of the projections below
that is documented as rebuildable from it. Do not add a new place that stores cost: add a query or a projection
over the ledger.

## Derived stores

| Store | Kind | Maintained by | Read by | Rebuild |
|---|---|---|---|---|
| `persistence_outbox_llm_usage.usage_total_cost_usd` | in-flight copy | the usage outbox writer, before the ledger row lands | the pending-spend half of `conversation_info_service` | none needed: a row counts only while its `usage_event_key` has no ledger row |
| `usage_summary_daily`, `usage_summary_hourly` | reporting projection | the reporting worker (`agentflow_core/billing/usage_summary.py`) | usage pages (`agentflow_core/app/endpoints/usage.py`) | `agentflow_core/scripts/backfill_usage_summary.py` replays the ledger per day/hour |
| `conversations.total_cost_usd` | cache | `AFTER INSERT` trigger `llm_usage_events_conversation_cost` (revision 0164) | no request path today: the chat header recomputes from the ledger (`conversation_info_service`) | query below |
| `execution_metrics.total_cost` | per-execution metric | `ExecutionService.log_execution_metrics`, from the in-process sum of the execution's LLM call costs | `ExecutionService.get_conversation_metrics` | not reconciled with the ledger; use the ledger for money |

`tenant_month_spend`, a trigger-maintained month-to-date counter added by revision 0208 for the per-call budget
preflight, was dropped by revision 0472 once that preflight moved to the funder authority and nothing read it.

`execution_metrics.total_cost` is exact `NUMERIC` since revision 0471; before it was the one cost column stored as
a binary float. It is an observability number for one execution, not an accounting record.

### Rebuild query

`conversations.total_cost_usd` (the trigger adds each ledger row's provider cost; adjustments are not included):

```sql
UPDATE conversations AS c
SET total_cost_usd = COALESCE(spend.total, 0)
FROM (
    SELECT conversation_id, SUM(total_cost_usd) AS total
    FROM llm_usage_events
    WHERE conversation_id IS NOT NULL
    GROUP BY conversation_id
) AS spend
WHERE spend.conversation_id = c.id;
```

Run it inside a maintenance window or with writers stopped for the affected conversations: the trigger keeps
adding while the statement runs.

## Budget charge is not provider cost

The funder budget (`agentflow_core/budget/funder_authority.py`, [funder-redis-authority.md](funder-redis-authority.md))
settles a **budget charge**: the amount a funder's cap is charged for an attempt. It is computed from captured
prices and policy, and it can differ from the provider cost in the ledger (a reservation ceiling, a correction,
a funder that is charged a different rate). Budget state lives in the funder tables, never in the cost columns
above, and the ledger never stores a budget charge in a cost column. Keep the two apart in code, reports and
docs: "spend" in a usage view is provider cost from the ledger; "budget used" is the funder's settled charge.

## Gates

- `DATA-6/float-money` (`scripts/check_schema_conventions.py`): a column named like money (`cost|usd|price|charge`)
  is exact `Numeric`, never `Float`. Count 0.
- `tests/unit/framework/test_no_float_money_columns.py`: every floating-point column in the schema is declared not
  money, whatever its name.
