---
name: datadog
description: Query Datadog observability data using the pup CLI. Use for checking service health, investigating errors, querying metrics/logs, viewing APM traces, and managing monitors. Also invokable as /pup.
argument-hint: <action> [service] [--from timerange]
allowed-tools:
  - Bash(pup *)
  - Bash(CLAUDECODE=1 pup *)
  - Bash(brew tap *)
  - Bash(brew install *)
  - Bash(which pup)
  - Bash(export CLAUDECODE=1 *)
  - Read
  - Grep
---

# Datadog (pup CLI)

## Before Running Any Command

```bash
which pup || (brew tap datadog-labs/pack && brew install datadog-labs/pack/pup)
pup auth status  # If "authenticated": false → run: pup auth login
```

Always set `CLAUDECODE=1` when invoking pup:
```bash
export CLAUDECODE=1
```

---

## Quick Answers

Match the user's question to the right command. **Use DDSQL for anything involving per-operation or per-tenant breakdowns.**

### Performance

**Slowest HTTP endpoints:**
```bash
pup ddsql table --query "SELECT resource_name, count(*) as hits, avg(duration)/1000000 as avg_ms, max(duration)/1000000 as max_ms FROM spans WHERE service = 'agentflow' AND operation_name = 'fastapi.request' AND env = 'ENV' GROUP BY resource_name ORDER BY avg_ms DESC LIMIT 20" --from 4h
```

**Slowest for a specific tenant** — add `AND tenant = 'TENANT'` to the WHERE clause.

**Compare tenants:**
```bash
pup ddsql table --query "SELECT tenant, count(*) as hits, avg(duration)/1000000 as avg_ms, max(duration)/1000000 as max_ms FROM spans WHERE service = 'agentflow' AND operation_name = 'fastapi.request' AND env = 'ENV' GROUP BY tenant ORDER BY avg_ms DESC" --from 4h
```

**Slowest PostgreSQL queries:**
```bash
pup ddsql table --query "SELECT resource_name, count(*) as hits, avg(duration)/1000000 as avg_ms, max(duration)/1000000 as max_ms FROM spans WHERE service = 'agentflow-postgres' AND env = 'ENV' GROUP BY resource_name ORDER BY avg_ms DESC LIMIT 15" --from 4h
```

**Slowest external API calls (LLM providers, etc.):**
```bash
pup ddsql table --query "SELECT resource_name, count(*) as hits, avg(duration)/1000000 as avg_ms, max(duration)/1000000 as max_ms FROM spans WHERE service = 'agentflow' AND operation_name = 'http.request' AND env = 'ENV' GROUP BY resource_name ORDER BY avg_ms DESC LIMIT 15" --from 4h
```

**Slowest LLM calls by agent:**
```bash
pup ddsql table --query "SELECT resource_name, count(*) as hits, avg(duration)/1000000 as avg_ms, max(duration)/1000000 as max_ms FROM spans WHERE service = 'agentflow' AND operation_name = 'litellm.completion' AND env = 'ENV' GROUP BY resource_name ORDER BY avg_ms DESC LIMIT 15" --from 4h
```

### Errors

**Most common errors by operation:**
```bash
pup ddsql table --query "SELECT resource_name, error_type, count(*) as occurrences FROM spans WHERE service = 'agentflow' AND env = 'ENV' AND error_type != '' GROUP BY resource_name, error_type ORDER BY occurrences DESC LIMIT 15" --from 4h
```

**Recent error logs (with stack traces):**
```bash
pup logs search --query="service:agentflow status:error" --from=1h --limit=20
```

**Errors for a specific tenant:**
```bash
pup logs search --query="service:agentflow @tenant:TENANT status:error" --from=1h --limit=20
```

**Error rate trend (time series):**
```bash
pup metrics query --query="sum:trace.fastapi.request.errors{service:agentflow,env:ENV}.as_count()" --from=24h
```

### Service Health

**Overall service stats** (hits, error %, latency percentiles):
```bash
pup apm services stats --env ENV --from 1h
```
Latencies are in **nanoseconds**. Quick jq conversion:
```bash
pup apm services stats --env ENV --from 1h | jq -r '.data.attributes.services_stats[] | "\(.service) \(.operation) p95=\(.latencyP95 / 1000000 | round)ms hits=\(.hits) errors=\(.errors // "0")"'
```

**List all services:**
```bash
pup apm services list --env ENV
```

**Service dependency map:**
```bash
pup apm dependencies list --env ENV --service agentflow
```

### Deployment Verification

Run in sequence after a deploy:
```bash
# 1. Is the new version receiving traffic?
pup apm services stats --env ENV --service agentflow --from 10m

# 2. Error spike since deploy?
pup ddsql table --query "SELECT count(*) as errors, avg(duration)/1000000 as avg_ms FROM spans WHERE service = 'agentflow' AND operation_name = 'fastapi.request' AND env = 'ENV' AND error_type != ''" --from 15m

# 3. Latency regression?
pup ddsql table --query "SELECT resource_name, count(*) as hits, avg(duration)/1000000 as avg_ms FROM spans WHERE service = 'agentflow' AND operation_name = 'fastapi.request' AND env = 'ENV' GROUP BY resource_name ORDER BY avg_ms DESC LIMIT 10" --from 15m
```

### Regression Detection ("Who broke this?")

Compare latency by deploy version (commit SHA):
```bash
pup ddsql table --query "SELECT version, count(*) as hits, avg(duration)/1000000 as avg_ms, max(duration)/1000000 as max_ms FROM spans WHERE service = 'agentflow' AND operation_name = 'fastapi.request' AND env = 'ENV' GROUP BY version ORDER BY avg_ms DESC" --from 24h
```
Then find the culprit: `git log --oneline <sha> -1` and `git show <sha> --stat`.

### Agent Execution

**Agent run durations:**
```bash
pup ddsql table --query "SELECT resource_name, count(*) as runs, avg(duration)/1000000 as avg_ms, max(duration)/1000000 as max_ms FROM spans WHERE service = 'agentflow' AND operation_name = 'agent.execute' AND env = 'ENV' GROUP BY resource_name ORDER BY avg_ms DESC LIMIT 20" --from 4h
```

**Agent errors by type:**
```bash
pup ddsql table --query "SELECT resource_name, error_type, count(*) as occurrences FROM spans WHERE service = 'agentflow' AND operation_name = 'agent.execute' AND env = 'ENV' AND error_type != '' GROUP BY resource_name, error_type ORDER BY occurrences DESC LIMIT 15" --from 4h
```

### Logs

```bash
pup logs search --query="service:agentflow status:error" --from=1h --limit=20
pup logs search --query="@dd.trace_id:TRACE_ID" --from=1h           # Trace → logs
pup logs aggregate --query="status:error" --from=1h --compute="count" --group-by="service"
```

### Dashboards & Monitors

```bash
pup dashboards list --output=table
pup dashboards url DASHBOARD_ID
pup monitors list --tag="service:agentflow"
pup monitors search --query="status:Alert"
```

### Not Supported in pup (use Datadog web UI)

- Trace search / flame graphs → `https://app.datadoghq.com/apm/traces?query=service:agentflow`
- Week-over-week comparisons (no time offset support)

---

## DDSQL Syntax Rules

- Always use `--query "..."` flag (not positional arg)
- Time range: `--from 4h` flag, **NOT** in SQL WHERE clause
- `percentile()` does NOT work with `GROUP BY` — use `avg()` + `max()`
- Table is always `spans`
- String values: single quotes (`service = 'agentflow'`)

---

## Reference

### Environments

Replace `ENV` in commands above with: `dev` or `prod`

Default to `dev` unless the user specifies otherwise.

### Service Names

| Service | Description |
|---------|-------------|
| `agentflow` | FastAPI backend (agents, tools, streaming) |
| `agentflow-postgres` | PostgreSQL queries |
| `agentflow-redis` | Redis commands |

### Span Tags (for DDSQL WHERE clauses)

| Tag | Available On | Example |
|-----|-------------|---------|
| `tenant` | All spans | `WHERE tenant = 'acme'` |
| `env` | All spans | `WHERE env = 'dev'` |
| `service` | All spans | `WHERE service = 'agentflow'` |
| `version` | All spans | `WHERE version = 'abc123'` (deploy commit SHA) |

### Metric Names (Don't Guess)

Base metric IS the duration. Do **NOT** append `.duration`.

| Want | Metric |
|------|--------|
| HTTP latency | `trace.fastapi.request` |
| HTTP hits | `trace.fastapi.request.hits` |
| HTTP errors | `trace.fastapi.request.errors` |
| PostgreSQL latency | `trace.postgres.query` |
| Redis latency | `trace.redis.command` |
| HTTP outbound | `trace.http.request` |

### Gotchas

1. APM stats return latencies in **nanoseconds** — divide by 1,000,000 for ms
2. Metric names: `trace.fastapi.request` NOT `trace.fastapi.request.duration`
3. DDSQL time ranges go in `--from` flag, never in SQL
4. `percentile()` cannot be used with `GROUP BY`
5. `pup apm services resources` requires `--operation` — run `pup apm services operations` first
6. `pup metrics search` is NOT a query — use `pup metrics list --filter "prefix"` to find metric names
7. Empty `series: []` means the metric name is wrong — verify with `pup metrics list`
