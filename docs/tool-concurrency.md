# Tool operation concurrency

The framework admits actual tool implementations after argument validation and
approval. One permit covers coroutine execution and complete stream consumption,
including cleanup. This applies to code-defined, custom and MCP tools, direct
calls, blocking delegated agents and background workers.

| Setting | Default | Scope |
| --- | --- | --- |
| `TOOL_ROOT_CONCURRENCY_LIMIT` | 10 | All tool operations with the same tenant and root call ID |
| `TOOL_TENANT_CONCURRENCY_LIMIT` | 40 | All root executions in one tenant |
| `TOOL_CONCURRENCY_WAIT_SECONDS` | 30 | Maximum admission wait before the operation is refused |

These settings require positive integers. Deploy the same values and Redis URL
to every API and worker replica. The existing `AGENTFLOW_MAX_CONCURRENT_TOOLS`
limit still bounds each dispatch batch; it cannot establish a whole-tree limit.
LLM provider concurrency, turn limits and spend budgets retain their own owners.
This is a concurrent-operation limit, not a limit on cumulative calls or on
the number of internal requests one tool performs.

The fleet-wide guarantee starts once every API/worker replica runs this code and
older executions have drained. An older worker does not participate in admission.

## Ownership and failure

With `REDIS_URL`, admission atomically acquires both root and tenant capacity.
It never holds one permit while waiting for the other. A unique owner renews a
60-second lease every 20 seconds, using Redis time. Release removes only that
owner. An interrupted acquire also releases its possible reservation. Unrenewed
owners expire after a crash; idle keys expire automatically.

A configured Redis failure refuses admission. Renewal failure or lost ownership
cancels the operation worker and drains its coroutine or stream before surfacing
non-retryable `TOOL_CAPACITY_LOST`: an action may already have produced effects
and must be inspected before repeating it. Admission failure/timeout before the
implementation starts is retryable `TOOL_CAPACITY_UNAVAILABLE`. Release cleanup
failure logs a warning and leaves the lease to expire; it never discards a known
completed result. Cancellation while queued starts no work and
retains the ordinary cancellation outcome. `tool_capacity_wait_ms` records time
spent waiting for admission in execution metrics.

Tool and ancestor-agent idle watchdogs include the admission allowance. A
caller's overall run/job deadline remains authoritative.

An uncontended operation adds one Redis admission and one release command, plus
one renewal per 20 seconds of execution. Saturated callers retry admission at
most four times per second within their bounded wait. No database query or
provider request is added per returned record.

Without `REDIS_URL`, a single event-loop pool enforces the same root and tenant
limits within that process. This mode supports standalone execution and offline
tests; it does not provide a fleet-wide guarantee. An unavailable configured
Redis never selects this mode.

Python cannot terminate an already-running synchronous tool thread. Such work
retains the existing tool-threadpool bound and timeout/cancellation behavior;
the operation permit bounds live framework workers, not an external provider's
work after a cancellation or a process/lease failure.

## Coordination

Sub-agent orchestration holds no operation permit while waiting for a child.
Approvals also precede admission. Code-owned tools whose purpose is to wait on
a parent, child, user or durable event declare `@tool(concurrency="coordination")`.
The bundled question, parent/child messaging and event-wait tools use this policy.
It is not a model-callable argument or a tenant override. Ordinary integration
work must retain the default `concurrency="bounded"`; a tool's own internal
fan-out still needs its own bounded I/O.

## Regression proof

- Component tests dispatch two real child agents and six real tool operations,
  verify the shared peak and parent results, and exercise cancellation while
  queued, local tenant isolation and an actual pending user question with one slot.
  A controlled timer proves a parent watchdog allows its descendant's admission wait.
- Redis integration tests use independent worker processes to prove root and
  tenant limits without blocking unrelated scopes. A streaming lease-loss test
  pauses the consumer and proves that the worker still drains. A Redis outage
  must prevent the implementation from running. Cleanup failure preserves a completed
  result, while lease loss after effects is explicitly non-retryable.

No schema, payload or migration change is required. Rolling back the code
restores batch-only limiting; removed workers' Redis leases expire naturally.
