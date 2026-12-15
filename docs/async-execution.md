# Background execution and goals

A conversation goal records what the user wants to achieve. A job records a unit of work that a worker can claim. A root turn holds the authority to write a response into a conversation. These records have different lifetimes. For example, a goal can wait for the user after its current turn finishes.

## Worker ownership

| Work | Owner | Recovery boundary |
| --- | --- | --- |
| Completion batches | Tenant batch worker and batch processor | The worker claims the job. Durable item results determine which work has already finished. |
| Provider batches | Batch worker submission and provider polling | Submitted jobs retain provider identity. Polling observes the provider outcome before settling items. |
| Background tool and sub-agent calls | Batch worker and async processor | The generation on the processing lease fences the worker. A job that writes to a conversation must also hold the applicable response authority. |
| Goal continuations and artifact follow-ups | Goal service and batch worker | The persisted goal and continuation determine eligibility. Starting a follow-up requires conversation turn ownership. |
| KB maintenance, evaluations, Lab recommendations and channel turns | Operation-specific handlers dispatched by the batch worker | Handlers own their operation payloads. A successful queue claim alone does not establish successful execution. |
| Periodic maintenance and reporting | Scheduled job worker | Lanes select eligible job types. Extensions can contribute scheduled job types and handlers. |

The seven goal and interaction dispatch kinds — `goal_check_now`, `goal_start_follow_up`, `goal_continuation_follow_up`, `goal_progress_follow_up`, `artifact_action_follow_up`, `goal_progress_after_artifact_action` and `question_answer_follow_up` — use the same [internal-wake lifecycle](../framework/batch/internal_wake_jobs.py) as completion and child-message wakes. Domain handlers keep their eligibility, actor, saved-input and result checks. The shared lifecycle owns the processing claim, distributed cancellation registration, renewable 90-second lease, 900-second execution bound, outcome persistence and deregistration. A hidden turn still needs its own conversation root-turn authority; a scheduling claim alone cannot write a root response.

Goal and interaction dispatches preserve their existing terminal policy for an ordinary failure: one attempt, with no newly introduced automatic paid replay. Busy check-now work defers for 10 seconds; the other six kinds defer for 30 seconds. Busy ownership, unavailable cancellation state and failed cancellation registration defer without consuming failed attempts. Completion and child-message wakes retain their existing three-attempt failure budget, 30-second failure backoff and two-second contention delay. A lost claim stops that worker without overwriting the new owner's outcome. Goal timers retain their separate timer-scheduling lifecycle.

Goal state and its model-facing event commit together; [goal transition durability](goal-transition-durability.md) describes legacy repair and its limits.

Internal timer-only waits (`delay`, timed `wait_until`, and `wait_for_any` with only timer/date branches) commit their continuation, every timer job, waiting checkpoint and transcript transitions together. A failed setup leaves the prior goal unchanged; retries reuse the committed continuation and branch jobs. External-event and mixed waits use a durable setup job only when their installed provider explicitly qualifies request-based recovery and cancellation; [external wait setup](goal-external-wait-setup.md) describes the provider contract, an example versioned host protocol and rollout. Other providers retain their existing saga and its unknown-acceptance limitation. The PostgreSQL rollback and idempotent-retry scenarios live in `tests/integration/test_atomic_goal_timer_wait.py`; the internal-eval goal-turn test exercises the real timer wake and resumed turn.

The executable operation inventory is maintained in [the batch worker](../framework/workers/batch_worker.py). Periodic scheduling uses [the scheduled job specifications](../framework/workers/scheduled_job_handlers.py). Inspect those sources when introducing an operation or diagnosing an unhandled job type.

## Goal lifecycle

The active states are `in_progress`, `waiting` and `blocked`. A checkpoint can move an active goal between those states or close it. Pausing preserves the goal for explicit resumption. Completion requires the recorded criteria and evidence to satisfy the goal contract.

```mermaid
stateDiagram-v2
    [*] --> Active
    state Active {
        [*] --> in_progress
        state waiting
        state blocked
    }
    Active --> Active: continue, ask user, wait or block
    Active --> paused: pause
    paused --> in_progress: resume
    Active --> completed: complete with evidence
    Active --> cancelled: cancel
    paused --> cancelled: cancel
    completed --> [*]
    cancelled --> [*]
```

A waiting goal can carry a delay, a time to wake, a set of events to wait for, or a system recheck. Its wake-up can trigger work. The worker still checks the current durable state. Terminal goals reject subsequent checkpoints. The [goal model](../framework/goals/models.py) defines checkpoint outcomes, and the [goal service](../framework/goal_runs/goal_service.py) applies user and agent transitions.

The tenant scheduler claims the `goal_reconciliation` job once per minute. Its execution record includes sweep counts or the failure that stopped the sweep. Eligible goals are reconsidered on the next occurrence. Adjust its cadence through scheduled-job administration.

Worker replacement and repeated execution require both a job ownership check and a conversation write fence when a job publishes a response. The concrete crash and cancellation cases are documented in [processing ownership](processing-ownership.md) and [root-turn ownership](root-turn-ownership.md).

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
artifact-action, artifact-goal-progress, question-answer and Lab-lane wakes must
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
integers, never booleans; goal/reason identities are exact nonempty strings.
Progress wake reason and object payload must appear together, and the reason
must belong to the existing progress-wake family. A continuation-only wake is
refused before job admission, rather than creating a durable job the worker
cannot execute. Optional eval/wake fields retain their existing omission and
wire shapes. Authorization, scope and funding snapshots remain under their
existing owners; fragment extraction does not erase or reinterpret them.

When a goal turn ends without a declared next step, the recheck continuation, delayed job, and waiting checkpoint commit together. Its deadline comes from PostgreSQL. Cancellation before commit rolls back all three, so retrying the same turn can schedule the recheck.

### External wait setup cancellation

External and mixed waits span provider acceptance, local workflow linkage, optional timers and the waiting checkpoint.
Before checkpointing starts, cancellation compensates a known setup: local continuation eligibility closes first,
then the known unlinked provider instance is cancelled. Cleanup has one five-second total deadline and drains despite
another caller cancellation. A spent local-close deadline does not start another provider request. Cleanup failure
logs only the continuation/run identities and error type; the original setup failure or cancellation remains visible.
A remote cancellation timeout does not prove that the remote workflow stopped. If local storage is unavailable, the
continuation may remain active and requires reconciliation rather than a false claim of successful cleanup.

Once checkpointing has started, its commit may already be durable. Caller cancellation preserves that uncertain wait,
as it does when retrying an already-linked wait; it is not evidence to withdraw accepted work. Retrying a committed
wait reuses its continuation and provider instance. A successfully closed failed setup refuses the same idempotency
key before another provider call.

This is bounded compensation, not a complete external-workflow journal. Cancellation before continuation creation
returns, hard-crash windows, and remote acceptance without a returned handle remain separate saga recovery work.
The existing provider idempotency identity and stored evidence are retained; no exactly-once remote effect or mixed
fleet qualification is inferred. The PostgreSQL cases in `test_goal_external_wait_setup.py` use a harmless local
workflow provider, including repeated cancellation, remote and local cleanup timeout, and cancellation after a real
wait checkpoint commit.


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
