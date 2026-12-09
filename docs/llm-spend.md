# Where LLM spend is stored

LLM spend lives in several tables. Exactly one is the source of truth; every other one is a cache, a projection
or an in-flight copy that can be rebuilt from it. When two disagree, the ledger wins.

## The source of truth: `llm_usage_events`

`llm_usage_events` is the ledger: one row per provider call, written once by the `record_llm_usage` outbox
handler (`framework/billing/llm_usage_outbox.py`) with `ON CONFLICT (usage_event_key) DO NOTHING`. Its cost
columns (`input_cost_usd`, `output_cost_usd`, `cached_cost_usd`, `cache_write_cost_usd`, `total_cost_usd`) are
unconstrained `NUMERIC` (revision 0211). The counted columns are immutable once inserted
(`llm_usage_events_counter_inputs_immutable`, revision 0208).

Corrections never rewrite a ledger row. They are appended to `llm_usage_adjustments`, and the **settled** cost of
a call is `llm_usage_events.total_cost_usd + SUM(llm_usage_adjustments.amount_usd)`
(`framework/billing/conversation_spend.py`).

Anything that reports or enforces spend reads the ledger (plus adjustments), or one of the projections below
that is documented as rebuildable from it. Do not add a new place that stores cost: add a query or a projection
over the ledger.

## Derived stores

| Store | Kind | Maintained by | Read by | Rebuild |
|---|---|---|---|---|
| `persistence_outbox.usage_total_cost_usd` | in-flight copy | the usage outbox writer, before the ledger row lands | pending-spend halves of `conversation_info_service` and `billing/monthly_spend.py` | none needed: a row counts only while its `usage_event_key` has no ledger row |
| `usage_summary_daily`, `usage_summary_hourly` | reporting projection | the reporting worker (`framework/billing/usage_summary.py`) | usage pages (`app/endpoints/usage.py`) | `scripts/backfill_usage_summary.py` replays the ledger per day/hour |
| `conversations.total_cost_usd` | cache | `AFTER INSERT` trigger `llm_usage_events_conversation_cost` (revision 0164) | no request path today: the chat header recomputes from the ledger (`conversation_info_service`) | query below |
| `tenant_month_spend` | counter | `AFTER INSERT` trigger `llm_usage_events_tenant_month_spend` (revision 0208) | only `framework/billing/monthly_spend.py`, which no production code calls | query below |
| `execution_metrics.total_cost` | per-execution metric | `ExecutionService.log_execution_metrics`, from the in-process sum of the execution's LLM call costs | `get_metrics_summary` | not reconciled with the ledger; use the ledger for money |

`execution_metrics.total_cost` is exact `NUMERIC` since revision 0471; before it was the one cost column stored as
a binary float. It is an observability number for one execution, not an accounting record.

### Rebuild queries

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

`tenant_month_spend` for one month (the same `ON CONFLICT ... DO UPDATE` restatement revision 0208 used; it
assigns rather than adds, so a re-run is idempotent):

```sql
INSERT INTO tenant_month_spend (tenant_name, month, user_id, principal_type, total_cost_usd, updated_at)
SELECT tenant_name,
       DATE_TRUNC('month', created_at AT TIME ZONE 'UTC')::date,
       COALESCE(user_id, ''),
       principal_type,
       SUM(total_cost_usd),
       NOW()
FROM llm_usage_events
WHERE created_at >= :month_start AND created_at < :next_month_start
GROUP BY 1, 2, 3, 4
ON CONFLICT (tenant_name, month, user_id, principal_type)
DO UPDATE SET total_cost_usd = EXCLUDED.total_cost_usd, updated_at = EXCLUDED.updated_at;
```

Run either inside a maintenance window or with writers stopped for the affected rows: the triggers keep adding
while the statement runs.

## Budget charge is not provider cost

The funder budget (`framework/budget/funder_authority.py`, [funder-redis-authority.md](funder-redis-authority.md))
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
