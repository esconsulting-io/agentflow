# Supervised background workers

Rulebook ASYNC-3, roadmap C27. Every background loop that a worker process runs is owned by the framework in
`agentflow_core/workers/supervision.py`. Worker code never writes `while True:`.

## The building blocks

- `supervise(name, factory)` starts a named task that runs `factory()`. If the loop returns or raises, the
  supervisor logs `worker.supervised.returned` or `worker.supervised.crashed` and restarts it with capped exponential
  backoff (1s doubling to 60s by default). A loop that ran longer than the cap before failing starts its backoff
  over. `supervised_tasks()` returns each loop's restart count and last error type for health reporting. Restarting
  drops the loop's local state, so a factory rebuilds what it needs on each call.
- `run_per_tenant_poller(spec, tenant_names)` is the polling loop shared by every per-tenant worker. A
  `PerTenantPoller` spec sets the interval, a per-tenant timeout, the number of concurrent lanes, whether each poll
  runs inside `tenant_context`, and whether a productive pass starts the next pass immediately.
  - Each pass reads the current tenant names, then runs up to `concurrency` lanes that share one iterator. The task
    count stays bounded, and a slow tenant holds up only its own lane.
  - Each tenant poll runs under its own `asyncio.timeout`. A timeout logs `worker.poll.tenant_timeout`, and an error
    logs `worker.poll.tenant_failed` with the worker, tenant and error type.
  - A tenant that keeps failing is skipped for a backoff window: 30s after the first failure, doubling up to
    15 minutes. One success clears it, and so does the tenant leaving the tenant list (`worker.poll.tenant_backoff`).
  - `before_pass(names)` runs before each pass. The batch worker uses it to stop the workers of removed tenants.
- `run_periodic(name, step, interval_seconds=..., timeout_seconds=...)` is the same loop for work that is not per
  tenant, such as tenant discovery and the conversation run reaper. `timeout_seconds=None` must be explicit and is
  only for a step that must finish what it started: the tenant provisioning worker
  (`agentflow_core/workers/tenant_provisioning_worker.py`) provisions one catalog page per pass and awaits each run.
- Heartbeats: both loops record a heartbeat on their supervised loop after every pass (`heartbeat()`, a no-op outside
  `supervise`). `SupervisedLoop.heartbeat_age_seconds()` is how long the loop has gone without finishing a pass, so a
  loop that is alive but stuck shows a growing age. The lifespan's `workers.heartbeat_monitor` loop calls
  `report_heartbeats()` every minute: it publishes the gauge `worker.heartbeat_age_seconds` tagged `loop:<name>`, and
  logs `worker.supervised.heartbeat_stale` once when a loop goes more than twice its interval plus 15 minutes without
  finishing a pass (`worker.supervised.heartbeat_recovered` when it finishes one again). Worker names stay off the
  public `/health`.
- `stop_supervised(tasks, timeout_seconds=...)` cancels every loop at once and waits for them together under one
  deadline, logging `worker.supervised.stop_timeout` with the loops still running. The lifespan shutdown gives all
  worker loops 10 seconds in total.

## Where they are used

`agentflow_core/app/lifespan.py` starts every background loop as `supervise("workers.<name>", ...)` and keeps the tasks in
`app.state.worker_tasks`, which shutdown cancels. That covers tenant discovery, batch processing, approval cleanup,
expired-cache cleanup, scheduled jobs, the outbox, the run reaper, MCP token and projection refresh, tenant
provisioning, funder recovery and the financial projection worker. The funder recovery worker also supervises its
Redis lane session (`workers.funder_redis_lanes`) inside its own task group.

## Gates

- The block rule `ASYNC-3/while-true` fails any `while True:` loop in `agentflow_core/app/lifespan.py` or `agentflow_core/workers/`,
  except in `supervision.py`, and any forever loop (a `while True:` with no `break` or `return`) anywhere else in
  `app/` and `framework/`, except in an async generator, whose consumer ends it. An owned task elsewhere iterates a
  helper from `agentflow_core.utils.async_tasks`: `every(seconds)` for a ticker, `queue_items(queue)` for a forwarder,
  `event_signals(event)` for a watcher. Count 0.
- The block rule `ASYNC-3/tenant-loop` fails `tenant_context(...)` entered inside a loop in the same scope: a worker
  that walks tenants itself has no per-tenant timeout. Write one tenant's work and run it through the poller.
- `tests/unit/app/test_lifespan_config.py::test_every_background_loop_is_supervised` starts a worker-mode lifespan
  with every optional worker enabled. It asserts that each started loop is supervised, and that the lifespan leaves
  no other long-lived task running, and that shutdown cancels all loops at once.
- `tests/unit/framework/test_worker_supervision.py` covers restarts, tenant binding, draining, the slow-tenant
  timeout and backoff, and the lane bound.

## Adding a worker

Write one bounded unit of work per tenant, `async def poll(tenant: str) -> int | None`, that returns how many items it
handled. Describe it with a `PerTenantPoller`, and start it from the lifespan with
`supervise("workers.<name>", lambda: run_per_tenant_poller(spec, tenant_names))`. Choose a tenant timeout that bounds
one poll, not the whole pass.
