# Tool replay safety

`Tool.run()` injects `runtime.execution.idempotency_key` for one logical call.
Its coordinates are the canonical tenant, conversation and call ID; a call
without a conversation uses its root scope. Approval decisions and worker
attempts do not create another operation key. A newly requested tool call has
another identity: this contract does not deduplicate semantically similar actions.

The code-owned `@tool(side_effects=...)` / `Tool(side_effects=...)` contract is:

| Policy | Execution and recovery |
| --- | --- |
| `unclassified` (default) | Ordinary execution stays unchanged. A reclaimed direct background tool job refuses automatic re-execution as outcome unknown. |
| `none` | The reviewed implementation has no business or paid side effects and can be replayed. |
| `idempotent` | The implementation owns a durable operation/provider ID and input-conflict checks. It may replay under that existing contract. |
| `once` | Commit a durable dispatch marker before entering the implementation; retain completion or unknown outcome after consuming its generator. An existing marker refuses another body entry. |

A model argument, tenant tool configuration or MCP read-only hint cannot select
this policy. `parallel_safe` independently controls concurrency; retrieval may be
safe to overlap but still make paid rewrite/embedding requests. It is not thereby
safe to replay. Calculator and KB document reading are explicitly `none`;
`evaluate_decisions` keeps its existing durable request ID and input/funding
conflict checks as `idempotent`. Artifact editing is `once`, including its
asynchronous generator and possible paid draft work.

## Durable evidence and unknown outcomes

Migration `0399_tool_operation_receipts` adds one compact row per opted-in logical
operation. It stores only the operation and immutable-intent digests, dispatch
attempt UUID, status and timestamps. Arguments, credentials, approval contents
and returned values are not copied into this table. Existing authorized job and
transcript persistence continue to own results. A completed marker means the
implementation finished; it does not guarantee its returned result was persisted
before a later crash.

The marker is committed before the body, and ownership covers generator
consumption. A crash, cancellation, timeout or receipt-write failure leaves
`started` or `unknown`, both refusing re-entry. There is no expiry, ownership
steal or automatic reset. A provider may have accepted the effect immediately
before the worker died. This is at-most-one framework dispatch for that key,
not exactly-once external delivery; it can perform zero effects. Reconcile the
actual external outcome before explicitly requesting a new action. Prefer a
provider's durable idempotency contract where one exists.

Once evidence cannot be deleted or rewritten to another intent; terminal rows
are immutable. Retention must preserve the operation tombstone, not blindly TTL
or delete it. Completion uses the original dispatch UUID, while admission
validates the current tenant, root writer and background claim when present.
No database transaction is held over tool/provider I/O.

Ordinary foreground `unclassified`, `none` and `idempotent` tools add no journal
I/O. A new `once` call performs one insert and one completion update in two short
transactions. A repeated key attempts an insert without changing the row, then
reads its immutable intent/status. Background
policy fields are projected by the existing claim UPDATE, without another
request-path query.

## Upgrade and recovery

A queued direct tool job records its code-owned policy. The actual claim carries
that snapshot and the persisted failed-attempt count. A policy change refuses
dispatch rather than silently treating historical mutations as safe reads.
An unclassified recovered job, or a historical recovered job missing a policy,
stops as `TOOL_OPERATION_OUTCOME_UNKNOWN` even if current code declares `none`.
An older unclaimed queued job can make its first attempt. An exact saved
pre-execution approval with no failed execution attempt can still resume its
original gate; an approval is not permission to replay a failed body.

Apply the additive migration before enabling `once` definitions. Drain older
API/worker replicas before claiming fleet-wide enforcement: older workers do
not honor the new policy or receipt. Their prior unmarked executions cannot be
inferred successful or safely replayed. Rollback preserves the table and stops
or drains pending opted-in work; it must not re-enable execution by removing
markers or weakening queued policies. No hosted fleet inventory or activation
is qualified by the local tests. Tenantless explicit local calls remain outside
the durable restart guarantee; production-like `once` calls require a tenant.

## Regression receipts

The named PostgreSQL/Redis/HTTP worker proof crashes a fresh worker immediately
after an independent HTTP receiver accepts its mutation, reclaims the actual
stale job and starts a fresh worker. The receiver must observe one effect and
the job must fail as unknown. Variants preserve that refusal when the code policy
is weakened or historical policy metadata is absent. The generator proof checks
that the marker stays started until the effect finishes, completed replay does
not run the body, independent root scopes do not conflict, and only evidence is
stored. The foreground test refuses any journal access while real tools finish;
existing safe-read/mutation concurrency coverage remains authoritative for slots.
