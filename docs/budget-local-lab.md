# Budget local lab

The budget lab proves the hard-stop admission lifecycle without cloud services.
It starts a fresh PostgreSQL database, transaction-mode PgBouncer, persistent
Redis, and a deterministic billable-provider fake on a Docker network that
denies external egress. Every run migrates a clean database to the current head
and removes its named containers, network, and volumes on exit.

## Developer gate

```bash
make test-budget-lab
```

The developer profile starts 50 attempts against one hottest subject. It proves
that reservations are all-or-none, the provider is called only after a durable
journal acknowledgement, every actual cost is recorded once, unused escrow is
returned, and ordinary admission does not mutate the shared monthly balance.
Its latency threshold is intentionally tolerant of developer-machine variance;
it is not release performance evidence.

## Integration gate

```bash
make test-budget-integration
```

This starts the same clean, internal-only topology and runs the real
PostgreSQL/Redis policy, grant, atomic admission, operation lifecycle,
settlement, reconciliation, reporting, scoped override, runtime-session, and
usage-outbox suites. It is the local correctness gate to run before the load
profile or any customer composition.

## Release gate

```bash
make test-budget-release
```

The release command runs two distinct phases. The burst phase starts 500
attempts simultaneously and requires at least 250 complete lifecycles per
second without overspend. The paced phase drives 1,000 operations at a target
300 starts per second and requires at least 250 completed lifecycles per second
with steady-state total pre-provider budget overhead p99 at or below 25 ms.
Separating the phases prevents queue delay from a deliberately simultaneous
burst being mislabeled as steady-state service latency. Do not lower these
values to make a run pass. Capture three qualifying runs under the same CPU,
memory, PostgreSQL, PgBouncer, and Redis settings. The versioned local release
envelope uses a bounded 20-connection application pool against PgBouncer's
20-connection transaction-mode server pool; changing that envelope is
diagnostic evidence, not a qualifying release run.

Both commands reject proxy use, verify external egress is unavailable, use an
isolated Redis database, and print a machine-readable `BUDGET_SCALE_RESULT`.
They never publish an image, change a source lock, contact a model provider, or
deploy an application.

## Safe overrides

The harness accepts these local-only overrides:

- `BUDGET_SCALE_OPERATIONS`
- `BUDGET_SCALE_CONCURRENCY`
- `BUDGET_SCALE_POSTGRES_POOL_SIZE`
- `BUDGET_SCALE_LAUNCH_RATE`
- `BUDGET_SCALE_RESULT_PATH`

Overrides are useful for diagnosis but do not constitute release evidence.
Only the unmodified release profile can satisfy the release gate.
