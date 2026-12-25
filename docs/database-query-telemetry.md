# Database query telemetry

AgentFlow installs `pg_stat_statements` in each tenant database through Alembic revision
`0148_database_query_telemetry`. The PostgreSQL server must already preload the module through
`shared_preload_libraries`; the migration intentionally does not change server or AWS configuration.

The operator report is read-only and opt-in. It opens a server-enforced read-only connection to each explicitly
selected tenant, applies a 10-second statement timeout, and returns at most 100 aggregate statement fingerprints per
tenant. It never selects or emits query text, bind values, prompts, tenant content, credentials, or secrets. There is
no application request-path hook and therefore no per-request logging or instrumentation overhead.

## Run the report

Select every tenant explicitly. Repeat `--tenant`, or set `TENANT`, `TENANT_NAMES`, or `TENANT_DATABASES` before
running the command. The command does not fall back to scanning all connectable databases.

```bash
uv run python agentflow_core/scripts/report_database_query_telemetry.py \
  --tenant tenant-one \
  --tenant tenant-two \
  --limit 20 \
  --min-calls 5
```

The JSON report ranks fingerprints by total execution time within the selected tenant database. `query_id` is the
PostgreSQL-generated statement identifier, not SQL text. Calls, execution time, row counts, shared-block activity,
temporary-block activity, and derived rates are aggregate values since `collector_reset_at`.

## Interpret the window

- Compare metrics only within the window beginning at `collector_reset_at`. A reset or restart without saved
  statistics changes the observation window.
- `collector_deallocations` indicates that PostgreSQL evicted statement entries because the configured statement
  capacity was exhausted. High or rapidly increasing values mean the visible top-N set is incomplete.
- A short `collector_age_seconds` can produce unstable rates. Collect a later report before acting on a new window.
- Query IDs are diagnostic fingerprints, not durable application identifiers. They can change after PostgreSQL major
  upgrades or query-normalization changes.
- The collection memory is PostgreSQL-instance scoped, but every statement query filters `dbid` to the currently
  connected tenant database. Reports must not be combined across tenants without retaining the `tenant` field.

## Rollout and rollback

Run the normal tenant migration orchestrator so revision 0148 is applied independently to every selected tenant.
The report fails closed when the extension is absent, installed in an unexpected schema, not preloaded, or the
connection resolves to a different database.

The migration downgrade intentionally leaves the extension and its accumulated statistics in place. Removing an
observability script must not destructively remove operator-owned telemetry state. If the extension itself must be
removed, handle that as a separately approved database operation after confirming no other tooling depends on it.

## Request-path query budgets

The following PostgreSQL tests exercise representative read paths. The ceilings cover SQL executed by the
operation on a bootstrapped tenant. The tests also check the returned resources, permissions or state.
Use the telemetry report above to identify which paths dominate a particular installation.

| Read path | SQL statements | Connection checkouts | Integration test module |
| --- | ---: | ---: | --- |
| Agent catalog | 3 | 2 | `test_agent_catalog_reads` |
| Agent detail | 6 | 3 | `test_agent_settings_reads` |
| Assigned artifact types | 5 | 1 | `test_agent_settings_reads` |
| Assigned skills | 5 | 1 | `test_agent_settings_reads` |
| Assigned knowledge bases | 4 | 2 | `test_agent_settings_reads` |
| Assigned guardrails | 5 | 1 | `test_agent_settings_reads` |
| Assigned prompt blocks | 3 | 2 | `test_agent_settings_reads` |
| Agent Lab candidate list | 3 | 1 | `test_agent_lab_read_efficiency` |
| Agent Lab latest run or queued job per lane message | 1 | 1 | `test_agent_lab_read_efficiency` |
| Conversation cursor page without a viewer attention filter | 3 | — | `test_conversation_cursor_pages` |
| Approval statistics by approver | 1 | — | `test_approval_statistics_postgres` |

Use `tests.fixtures.query_budget.measure_queries(engine.sync_engine)` around a read to capture its SQL and
checkouts. Keep fixture setup outside the measurement and vary the number of visible rows to catch per-row reads.
