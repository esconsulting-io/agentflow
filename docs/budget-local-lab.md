# Budget local lab

The budget lab runs budget correctness checks without cloud services. It starts
a fresh PostgreSQL database, transaction-mode PgBouncer, persistent Redis, and a
deterministic billable-provider fake on a Docker network that denies external
egress. Every run migrates a clean database to the current head and removes its
named containers, network, and volumes on exit.

## Integration gate

```bash
make test-budget-integration
```

This runs the real PostgreSQL/Redis policy store, Redis escrow, reporting,
scoped override, runtime-session, and usage-outbox suites. It is the local
correctness gate to run before the accounting profile or any customer
composition.

## Accounting profile

```bash
scripts/run_budget_lab.sh accounting <scenario>
```

`scripts/manual/budget_load/lab.py` drives evaluation runs and `/api/v1/llm/chat`
calls through real API and worker processes and checks every financial
invariant against PostgreSQL attempt evidence, the Redis funder and user
counters, the controlled provider's request log, and the public API reports.
Scenarios: `smoke`, `matrix`, `ledger`, `load`, `kill`, `rpm`,
`user-cap-eval`, `fresh-unestimated`, `funder-lost`, `withdrawn`.

Both commands reject proxy use, verify external egress is unavailable, and use
an isolated Redis database. They never publish an image, change a source lock,
contact a model provider, or deploy an application.
