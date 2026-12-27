# Background execution

## Worker ownership

| Work | Owner | Recovery boundary |
| --- | --- | --- |
| Completion batches | Tenant batch worker and batch processor | The worker claims the job. Durable item results determine which work has already finished. |
| Provider batches | Batch worker submission and provider polling | Submitted jobs retain provider identity. Polling observes the provider outcome before settling items. |
| Background tool and sub-agent calls | Batch worker and async processor | The generation on the processing lease fences the worker. A job that writes to a conversation must also hold the applicable response authority. |
| Artifact follow-ups | Batch worker | Starting a follow-up requires conversation turn ownership. |
| KB maintenance, evaluations, Lab recommendations and channel turns | Operation-specific handlers dispatched by the batch worker | Handlers own their operation payloads. A successful queue claim alone does not establish successful execution. |
| Periodic maintenance and reporting | Scheduled job worker | Lanes select eligible job types. Extensions can contribute scheduled job types and handlers. |

## Detached caller completion

Run-completion callbacks use a private encrypted PostgreSQL destination and an
outbox inserted atomically with the terminal run CAS, including bulk orphan
recovery. Post-commit notification is a latency optimization. HTTP retries are
at least once and correlate by run ID; receivers must deduplicate. See
[callback persistence, restart and mixed-worker behavior](run-completion-callbacks.md).

Delegated turn-budget checkpoints retain each existing pre-model, refund, retry
and forced-final boundary. Their store locks and validates the actual current
claim on every call, but identical JSONB state does not rewrite job metadata.
Changed budgets commit before execution continues. This reduces duplicate row
and TOAST updates without caching authority or weakening crash/resume limits;
it intentionally does not remove ownership-check round trips or combine changed
states into an unimplemented step-checkpoint protocol.

## Reclaimed sub-agent turns

A reclaimed background sub-agent keeps its invocation identity and reloads only
its own scoped conversation parts under the new processing claim. It reserves a
fresh sequence block before writing. Committed tool requests/results remain in
history, and a saved completed `final_response` can settle the job without
another model call. Nonstream segments commit the marker with complete content
and have no lifecycle status; streamed segments must be completed. A trailing
text candidate without that completion checkpoint
is retained as durable evidence but omitted from recovery replay; it cannot be
promoted into the final job result. Recovery continues from the preceding user
input or tool round. The two crash outcomes are exercised by
`test_reclaimed_child_reuses_only_a_committed_final_answer` in
`tests/integration/test_manager_wait_runtime.py`.

This is scoped transcript recovery, not a general step-execution journal. An
unanswered tool request retains its uncertain-outcome representation rather than
being silently reexecuted. Native event waits restore their exact model-round
budget from their participant slot. Ordinary background sub-agents now persist
scalar budgets before model execution and at refund/retry boundaries, under the
exact current claim, invocation and executing agent. Reclaim restores that budget
rather than admitting fresh rounds. A version-1 `delegated_turn_checkpoint`
envelope contains the executing agent and a version-5 budget; version 5 also
represents a first-round pre-output refund at turn zero. Native waits keep their
existing version-4 format. These short transactions add no foreground I/O and
hold no database session across model or tool execution. The worker crash case
`test_reclaimed_child_cannot_restart_its_admitted_model_round_budget` proves the
admitted two-round cap survives reclaim.

Historical jobs without this envelope retain transcript-only recovery. Older
workers ignore the ordinary checkpoint, so budget preservation requires upgraded
workers; deployment must drain older workers before claiming that guarantee.
This field adds no permission to replay uncertain side effects. Detached
foreground runs without an accepted recovery checkpoint are reaped rather than resumed. Arbitrary
external effects and provider output that never committed cannot be recovered
from conversation parts alone.

A deliberate foreground failed-turn retry can repeat an unanswered tool only
when its durable request captured the code-owned `tool_replay_policy="none"`
declaration. The declaration is written with the existing request before the
body runs; recovery does not infer it from today's catalog. If such a read has
no response, admission retires its request from active history in the existing
failed-attempt transaction, retaining the original audit row and input. It does
not invent a successful read result. A completed read whose completion journal
could not commit can therefore be attempted again under the original user
message and a new run. Missing historical policy, unclassified/idempotent/once
tools and sub-agents with uncertain outcomes still require reconciliation.
This is safe retry classification, not automatic foreground checkpoint resume;
repeating a read can still incur its normal provider costs.

### Short-lease crash recovery

Crash-recovery classification includes both the public async-task family and
every operation in the shared internal-wake lease family. In particular,
artifact-action, question-answer and Lab-lane wakes must
not fall through to generic batch requeue merely because they have specialized
dispatchers. Their 90-second leases retain the existing bounded async
`failed_attempts` recovery and exhaustion behavior. Public task access and worker
routing remain separate contracts; this recovery union does not expose internal
jobs as user async-tool results. Root-run orphan settlement remains on the
existing independent fenced takeover/sweep paths.

### Async routing payloads

`AsyncJobTarget` is the shared strict routing fragment used by tool/sub-agent
enqueue and async dequeue. An explicitly supplied agent or conversation identity
must be a nonempty string without surrounding whitespace; an invalid field is
not discarded just because the other identity is valid. A missing or `None`
agent identity may still resolve through a valid conversation. Other payload
fields retain their operation-owned contracts; this fragment does not normalize
or discard the rest of the persisted payload, and is not a complete per-operation
payload/JobSpec registry.

Goal check-now and progress jobs also share strict `GoalVersionPayload` and
`GoalProgressPayload` fragments at enqueue and dequeue. Versions are positive
integers, never booleans; reason identities are exact nonempty strings.
Progress wake reason and object payload must appear together, and the reason
must belong to the existing progress-wake family. A continuation-only wake is
refused before job admission, rather than creating a durable job the worker
cannot execute. Optional eval/wake fields retain their existing omission and
wire shapes. Authorization, scope and funding snapshots remain under their
existing owners; fragment extraction does not erase or reinterpret them.

### Sequential foreground approval handoff

With durable foreground approvals and foreground step recovery enabled, a human
root-agent turn can park one plain blocking tool call that does not require a request bearer, retain its exact
recipient and decision, and resume from its accepted transcript. Additional
single-tool waits in that same root require
`AGENTFLOW_FOREGROUND_APPROVAL_SUCCESSORS_ENABLED=true` (default false). Each
checkpoint retains its predecessor job and original run; one initial checkpoint
per run and one successor per predecessor are enforced in PostgreSQL. A parked
successor is the positive handoff evidence. A merely prepared card is not.

A serial delegated chain records an accepted continuation frame at each single-child
boundary. Each frame retains its saved definition, invocation, input sequence,
selected assignment/relationship authority, effective parameters and consumed model
budget. Recovery completes the deepest approved tool, resumes that agent and applies
its canonical execution result before advancing its parent. Inherited tools retain
their original assignment owner. Changed definitions or revoked relationships refuse
another effect or model request. In durable mode, parallel ancestors, user-token
tools and capabilities without accepted authority fail with
`DURABLE_APPROVAL_UNSUPPORTED` before a card or in-memory waiter is created.
Recovery never infers their missing frames, branch joins or credentials.

The predecessor's current claim generation and model-dispatch step must match
its current root writer before a successor can be accepted. Parking drains and
seals that root issuer. Reclaimed predecessors retire without replaying their
tool/model and cannot settle the handed-off run. Late old-issuer writes remain
fenced. The original bearer is never captured. Reconnected recipients resolve
the current persisted card; duplicate decisions retain the public 409
`approval_resolved` contract and the original attributed response.

Redis loss does not erase the accepted wait or its SQL charges. A linked wait
whose budget projections are unavailable stays queued, without spending an
attempt or starting its tool. The existing privileged tenant/user reconciliation
must rebuild those projections from SQL before execution. This readiness check
does not reserve funds or authorize a later model call; normal funded admission
still applies. A loss after execution starts remains subject to the existing
conservative unknown-outcome refusal.

Apply migration 0426 before activation and upgrade **all** checkpoint readers and
workers before enabling the successor gate. Older lifecycle readers assume one
checkpoint per run and can misclassify a completed predecessor as the current
wait. Existing single-wait installations therefore remain unchanged by default.
Disabling the gate stops new linked admissions but must keep compatible workers
consuming already accepted waits. Predecessor jobs cannot be deleted while a
successor retains their evidence; schema downgrade refuses retained successor
history. Do not delete that history to permit rollback.

`test_second_root_wait_survives_worker_and_redis_loss_without_repeating_effects_or_charges`
qualifies normal HTTP chat, a real worker-process exit after the second park,
Redis restart, reconnect, duplicate and unauthorized decisions, projection
recovery and exact retained charges using a localhost provider and harmless
file sink. Populated migration coverage preserves old waiting and completed
records. This qualifies sequential root waits, not nested sub-agent stacks,
parallel approval groups or replay of uncertain provider/tool dispatch.


Ordinary root tool joins can also receive an independent durable recovery ticket under
`AGENTFLOW_FOREGROUND_STEP_RECOVERY_ENABLED`. The ticket certifies fully applied terminal branches, preserves the accepted
frame/budget and requires an exact expired writer before adoption. It never replays a tool or a dispatched model request.
Cooperative system interruption at that safe join is recoverable; explicit Stop is terminal. Bearer-only selected catalogs
stay live with an explicit unavailable recovery status. Synchronous service/internal/auth-free tools keep their blocking
contract. See [ordinary foreground joins](durable-background-approvals.md#ordinary-foreground-joins) for rollout and refusal
bounds.

### Native turn delivery and hidden input timing

The shared app start service returns an owned `AgentEventStream` for streaming native callers. Native subscribers consume
public event dictionaries and close the stream (for example with `contextlib.aclosing`) when they stop reading. Closing
releases their exact capacity lease and detaches the source; the detached execution retains its existing ownership.
Slack consumes these events directly rather than encoding and decoding an in-process HTTP SSE response.

HTTP routes explicitly pass `agent_turn_http_response` as the delivery adapter. It takes the source and capacity into the
existing SSE owner before the detached producer starts, preserving HTTP framing, timeout, disconnect, replay and setup
failure cleanup. A registered callback returns the existing typed `CallbackChatAccepted` receipt natively; the same HTTP
adapter produces its existing202 JSON response. Non-stream completed receipts remain dictionaries. There is one execution
and preparation owner; delivery does not add an agent loop.

Human chat input is deliberately committed before waiting for root ownership, so an interrupted/busy request cannot lose
its accepted message. A hidden follow-up seed is deliberately committed under root ownership after its idempotency and
current root-agent checks. Hidden turns now reject unavailable root agents before creating the seed or calling a provider.
Both paths use the same persisted root history/checkpoint selection and normal Agent preparation for runtime guardrails,
tool/resource authority and funding. User attachment/enrichment and hidden trigger/receipt preparation remain their own
input semantics; merging their commit timing would change accepted-input and replay behavior.
