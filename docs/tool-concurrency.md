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
to every API and worker replica. `AGENTFLOW_MAX_CONCURRENT_TOOLS` is retired and rejected at startup; migrate it
to `TOOL_ROOT_CONCURRENCY_LIMIT`. No outer batch semaphore holds permits while
coordination tools wait for children. `SUB_AGENT_MAX_DEPTH` is a positive integer
(default 4), shared by dispatch validation and the model-facing depth context.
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

## Side-effect safety

`@tool(parallel_safe=True)` (or the corresponding `Tool` constructor argument)
is an explicit code-owned promise that the implementation may overlap other
qualified operations in its root. The default is `False`: undeclared, custom
and imported MCP operations are exclusive. Tool names, auth type, HTTP methods,
remote read-only hints and model arguments never grant this permission. The
calculator, KB retrieval and KB source-document reader opt in; additional tools
require review of their actual effects before opting in. Retrieval's citation
handles use the canonical per-conversation transactional allocator and advisory
lock; overlapping searches do not assign one handle to different sources.

Consecutive qualified calls in a model batch may overlap. Blocking unqualified
calls form barriers in emitted order, including against adjacent read groups.
The shared operation admission also excludes a bounded unqualified operation
from all other bounded operations with the same tenant/root identity, including
sibling agents and background workers. Independent roots retain their own
capacity. This is not a tenant-wide lock on a business resource or a transaction
across tool calls; errors do not roll back earlier successful actions.

A nonblocking call returns after dispatch, so its batch barrier orders dispatch,
not the eventual completion of separate jobs. Their implementations still use
shared/exclusive admission. Use blocking calls when one action depends on the
previous result. A queued operation retains the configured bounded admission
wait and may be refused without starting if a long-running writer occupies its
root. Existing cancellation, timeout and partial-effect rules still apply.

Coordination and sub-agent orchestration run outside these batch barriers and
do not hold an operation permit while awaiting children. Progress inspection,
Stop, parent/child messaging, questions and durable-event waits use the explicit
coordination policy so an occupied child can still be observed and stopped.
A bounded tool must not await another bounded tool in the same root while
holding its exclusive operation lease; orchestration belongs in coordination.

The existing Redis admission/renew/release commands now include one additional
same-slot, expiring root-owner set for exclusivity. Local execution mirrors the
same policy. There is no added database query or Redis round trip. Every renew
and release retains the random owner token; loss of an exclusive marker is
ownership loss, not permission to restart the action.

Old workers ignore exclusivity. Qualify and drain old API/worker processes and
their in-flight operations before relying on this guarantee across a deployment.
A rollback restores their earlier parallel behavior; no schema or key rewrite
is required, and idle leases expire. Cancellation cannot retract an external
side effect or terminate an already-running Python thread. Unknown outcomes
still require the corresponding domain recovery procedure. Local tests do not
establish that any hosted fleet completed this transition.

## Coordination

Sub-agent orchestration holds no operation permit while waiting for a child.
Approvals also precede admission. Code-owned tools that wait on or control
parent/child/user/event work declare `@tool(concurrency="coordination")`.
The bundled progress, Stop, question, parent/child messaging and event-wait tools use this policy.
It is not a model-callable argument or a tenant override. Ordinary integration
work must retain the default `concurrency="bounded"`; a tool's own internal
fan-out still needs its own bounded I/O.

## Regression proof

- `test_safe_read_groups_surround_ordered_mutations_without_blocking_coordination`
  proves concurrent reads, ordered blocking mutations, post-write visibility and
  a coordination waiter that needs those mutations to finish.
- `test_independent_tool_runners_cannot_overlap_undeclared_mutations` runs actual
  `Tool.run` callers outside the batch scheduler and protects against lost
  updates. Queued batch cancellation retains one result per admitted call and
  does not start the deferred mutation.
- Component tests dispatch two real child agents and six real tool operations,
  verify the shared peak and parent results, and exercise cancellation while
  queued, local tenant isolation and an actual pending user question with one slot.
  A controlled timer proves a parent watchdog allows its descendant's admission wait.
- Redis integration tests use independent worker processes to prove root and
  tenant limits without blocking unrelated scopes. Reviewed readers share a
  root below its numeric cap, while a writer excludes readers and other writers.
  Expired owners cannot renew or remove their replacement's exclusive lease. A streaming lease-loss test
  pauses the consumer and proves that the worker still drains. A Redis outage
  must prevent the implementation from running. Cleanup failure preserves a completed
  result, while lease loss after effects is explicitly non-retryable.

No schema, payload or migration change is required. Rolling back the code
restores batch-only limiting; removed workers' Redis leases expire naturally.
