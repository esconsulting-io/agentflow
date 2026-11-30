# Durable pre-execution approvals

This is a forward protocol gated by `AGENTFLOW_DURABLE_BACKGROUND_APPROVALS_ENABLED` (default `false`).
It qualifies only the top-level approval gate of a claimed `tool_async` or `sub_agent_async` job, before its
executable body or model starts. A separate foreground protocol is described below. When the corresponding durable mode
is enabled, an unsupported approval shape fails with `DURABLE_APPROVAL_UNSUPPORTED` before creating a card, in-memory
future or effect. It never silently downgrades to a live-owner wait. With durable modes disabled, the existing live
workflow remains available; replaying a paid agent is not a recovery substitute.

## Persistence and resume

Migration `0387_approval_dispatch_wait` creates `approval_dispatch_waits`. Each job has at most one immutable approval
intent containing the exact approval ID, actor, conversation, call, arguments, evidence, parent, and root. The intent is
committed before creating its approval artifact, so a crash between them reconstructs the original card. No process-local
future or Redis owner lease is registered for this protocol. Existing approval artifacts are never converted or inferred
to be resumable just because their old owner disappeared.

The approval-required event is emitted and persisted through the normal runner. A nonterminal park then unwinds the
producer. Only after its producer, heartbeat, and cancellation registration finish does the supervisor seal that exact
claim's writer intents and release its claim. The existing job remains queued with `run_after` set to the approval deadline
(or an indefinite future time for an untimed approval); its worker capacity slot is released. A foreground turn can run.

The decision API checks the original approver and the actual durable job binding before using the existing atomic pending
approval transition. The transaction also share-locks the exact active job and wait binding, so a concurrent Stop cannot
approve a terminal job after the API precheck. No live Redis coroutine owner is needed. A decision queues the same job; a bounded worker reconciliation
recovers a crash between the artifact commit and queue update. A decision arriving while the original producer is draining
cannot start a concurrent attempt: the job stays processing until the exact claim is released.

On resume, the worker reuses the original job, approval, conversation, tool call, parent and root. The gate verifies the
saved request against both the admitted dispatch and its canonical artifact. Approved argument edits use the existing
validation and permission recheck. The saved approval policy remains authoritative even if the current tool definition
disables approval; fresh process-local tool identifiers do not replace the original card identity. Denial, cancellation,
and expiry do not execute the body. The protocol does not claim
exactly-once effects if a worker dies after the body starts; the normal job recovery/idempotency contract still applies.

The ready-wait reconciliation uses one locked, bounded query with `SKIP LOCKED`; resumed records leave the partial parked
index. Completed jobs cannot be requeued by a late decision or reconciliation pass.

## Activation and rollback contract

1. Apply the additive migration and deploy with the gate disabled. Preserve the upstream atomic remote-decision CAS
   (`RemoteApprovalOutcome`) for existing live approvals.
2. Inventory the actual image/version of every approval API reader, cleanup worker, and executable worker. All must support
   this protocol before enabling it. A resource inventory or migration head alone is insufficient evidence.
3. Qualify the enabled path with disposable PostgreSQL and Redis, including a literal Redis process restart, fresh approval
   manager and worker, approval/denial, exact call identity, and no remaining capacity slot or local future while parked.
4. Enable the gate only through an explicitly authorized coordinated rollout. This document grants no rollout authority.
5. For rollback, pause new execution admission and settle or cancel durable waits through authorized APIs while compatible
   readers/workers remain running. Verify no active parked waits or decision-to-queue gaps remain before disabling the gate
   or reverting readers/workers. Do not send new protocol cards to old API managers: they can classify an ownerless card as
   orphaned or reject the new marked card content. Retain the wait records; do not downgrade by deleting approval state.

The gate controls creation and worker reconciliation. Disabling it with active waits is not a supported rollback shortcut.


## Single foreground tool handoff

`AGENTFLOW_DURABLE_FOREGROUND_APPROVALS_ENABLED` is independently default-off. Migration
`0413_foreground_approval_checkpoint` adds an explicit `foreground_v1` protocol and a reference-based checkpoint.
The qualified slice is a tool that does not require a request bearer, a human recipient, trusted funding and live
effects, either called directly or as a single blocking tool call in ordinary chat. A serial chain of delegated agents
can hand off the same wait when every ancestor has exactly one admitted child in that model round. Each frame records
its saved agent revision, call/parent/depth, canonical input sequence, accepted generation settings, remaining turn
budget, selected tool assignment owners/fingerprints and selected child relationship fingerprints. DefaultSubAgent's
inherited tools retain the parent's assignment authority and the child's execution identity. Generated capabilities
without accepted assignment/relationship authority remain unqualified. Parallel tool/child approval groups lack a durable
branch-join record; user-token-dependent tools lack a resumable credential capability. Durable mode refuses those shapes
with `DURABLE_APPROVAL_UNSUPPORTED`, including escalating policies, before publishing an approval card. Automated/isolated
runs, eval environments and ephemeral skill previews are not qualified for foreground handoff. No bearer credential is
captured or reconstructed.

Internal-auth tools use their existing installation-owned proxy capability and normal tool-auth revalidation; durable
recovery grants no new permission. A literal `auth="user"` tool still requires the original request bearer and forbids
nonblocking dispatch. An explicitly selected tool whose known approval policy requires an unsupported auth/execution mode is
rejected before Agent preparation or any model request, with the selection preserved. Dynamic approval requirements and
implicit catalogs are checked again at the actual approval gate. A parallel checkpoint for just one sibling could repeat
completed effects or advance the parent before another sibling settled; that data-integrity boundary requires a branch
journal and join protocol before parallel approval recovery can be enabled.

The original HTTP execution persists its request and card, seals its root writer and parks the same run as
`waiting_for_user`. It releases its root lease and capacity. The checkpoint stores accepted runtime policy and identities;
arguments and results remain with their existing authorized transcript/approval owners. For chat, it additionally records
the original user-turn reference, effective generation settings and consumed turn-budget cursor, without copying history.
After completing the approved child, the worker awaits canonical outbox application and verifies the terminal result,
rebuilds local history with provider reasoning provenance, retains the enriched original user row, and advances to the
next model round with the accepted budget and model. A nested handoff resumes the deepest frame, durably completes its
existing execution request/response, and only then restores its parent. Every ancestor unwinds before the root parks;
a child cannot release its parent's writer. Each frame uses the normal agent preparation, history replay and execution
completion owners. Current definition or relationship changes refuse the continuation before another effect or paid
request. Neither an earlier model turn, delegated call nor completed tool is replayed.
An intervening newer user input detected before dispatch refuses the old continuation; merging that input with a parked
turn is not qualified. A further approval wait requires the separately gated successor protocol below. A fresh worker
validates the original recipient, conversation access, accepted frame authority, current tool assignment and saved
approval policy before the body can start.
The approval decision transaction also locks and checks the exact open foreground run, preventing a decision from
committing after cancellation even when the initial API lookup observed an active job.

Before handoff the worker waits for every previously admitted root persistence intent to drain. It then atomically
creates one successor issuer, invalidates the old writer and marks the checkpoint started. A repeated delivery cannot
execute that body again. Historical started checkpoints have an unknown outcome and refuse automatic body replay;
operators must inspect the retained result/effect evidence. This is conservative recovery, not an exactly-once guarantee.

After migration `0422_foreground_step_recovery`, the separate default-off
`AGENTFLOW_FOREGROUND_STEP_RECOVERY_ENABLED` gate lets a new worker capture positive phases for a single approved
normal-chat child. A replacement may resume `prepared` work before tool dispatch, or reuse the canonical applied
`tool_complete` result before model continuation. Arguments/results remain in their original authorized parts. The
worker commits `tool_dispatching` before entering the approved body and `model_dispatching` before `Agent.run`;
either interrupted phase refuses automatic replay, including a body that performed an effect but never returned.
A crash after a result applies but before `tool_complete` commits is also conservatively unknown. Model preparation
may not yet have sent a request; absence of a receipt is never used as proof. This is not general model-step replay.

Recovery rechecks recipient/access, accepted tool policy and latest user-turn ownership; it locks the exact new job
claim and replaces an expired root issuer only after its admitted intents drain. New phase writes require that live
claim and root, so delayed predecessors cannot certify or dispatch the successor. A bounded lineage records each
committed root adoption before Redis handoff, allowing takeover whether the predecessor died before or after its
Redis CAS. The journal accepts only those certified earlier generations, never a finished or unrelated producer.
The resumed child and model share one root cancellation registration. A retained Stop carrying the exact tenant and
user remains binding across attempts of that immutable run; ordinary call registrations keep their generation fence.
Bare historical markers and missing/foreign owner attribution cannot authorize this transfer. A Stop requested while
the worker is dead may initially report `cancellation_requested`; the replacement settles cancellation before any body.
At most three successor root adoptions are certified. Execution failures use the finite three-attempt policy; normal
transient capacity deferral does not consume an attempt. The legacy
Redis compatibility lock must expire as well as the PostgreSQL lease after a real process death.

Upgrade all workers before enabling step capture. Older workers can read the unchanged version-1 checkpoint, but
refuse an already-started successor; mixed versions retain safety, not recovery liveness. No old started checkpoint
is backfilled. Disabling the new gate stops new capture; upgraded workers still drain existing positive checkpoints.
Keep compatible workers until these drain before rollback; the additive migration intentionally retains evidence.
With step recovery disabled, phase persistence adds no statements to ordinary chats or read-only tool calls.

Both ordinary orphan-recovery entry points defer to an exact active positive-step owner. They preserve only a
prepared/tool-complete checkpoint whose issuer matches the run, with an unsealed/unrevoked writer, remaining
certified adoption capacity, and its matching queued/processing foreground recovery job. A terminal job, missing
or unsafe evidence, or a newer root generation does not receive this exemption. Otherwise the general sweeper
could fail the run between worker death and recovery. The point and bulk classifiers share one SQL predicate;
indexed checkpoint/run and job identities keep this inside the existing statement, with no per-run client queries.
The crash tests deliberately age the run and invoke both real orphan paths before replacement-worker polling.
An exhausted queued successor is separately verified to become eligible for the normal bulk orphan transition.
Transient database capacity defers without spending an attempt; the persisted start barrier still prevents unsafe replay.
Bounded worker reconciliation cancels queued continuations of terminal roots and fails open roots whose continuation
has terminated, retaining the checkpoint, approval and tool evidence. Normal terminal-run callback persistence applies.

The Redis run journal suspends instead of finishing while waiting. Its successor continues monotonic frame IDs under a
new producer token; delayed old writers and competing successors are refused. Connected clients and reconnecting clients
receive the same frame wire contract. Expired Redis history is not recreated: the events endpoint returns its existing
410 response and the conversation snapshot remains the durable recovery path.

Local qualification uses actual direct-tool and normal-chat HTTP, approval HTTP, PostgreSQL records, a literal Redis
restart and real worker polling with a harmless file sink (`test_foreground_approval_dispatch.py`). Only the model
transport is scripted; no paid-provider quality or billing qualification is claimed by this journey. It covers fresh tool
reconstruction, saved approval policy after a definition change, approval and denial followed by model continuation,
original child identity, persisted result replay, preserved model and turn budget, no bearer capture, one execution despite
repeated delivery, cancellation between approval lookup and CAS, and failed/interrupted continuation recovery.
`test_foreground_approval_handoff.py` additionally qualifies connected and reconnecting readers, stale issuers, pending-intent drain and expired-journal snapshot recovery.
`test_nested_foreground_approval.py` uses recorded native HTTP, real funding, PostgreSQL, a hard-exit worker and Redis
restart to protect nested frame/result replay, inherited assignment ownership, exact remaining model budgets and exact
per-send charges. It refuses a changed parent definition or revoked relationship before another effect or model send.
Hosted provider quality and fleet rollout remain separate. Concurrent batches, user-token tools and generated capability
replay without accepted authority are unqualified for recovery; funded wire cases protect their explicit capability
refusal instead of a memory-only wait. A targeted concurrent-publisher Redis test also protects preparation/progress
frames from colliding on one producer's public sequence while retaining cross-producer fencing.

Activation requires all API, cleanup and worker processes to understand both protocols before enabling the foreground
gate. Existing rows remain `background_v1`; old ownerless foreground cards are never inferred to be resumable. Drain or
cancel foreground waits through compatible readers/workers before rollback or disabling this gate. The background gate
alone does not enable new foreground handoffs, protecting installations that already enabled background approval recovery.

The phase qualification in `test_foreground_approval_dispatch.py` starts a separate Python worker and terminates it
with `os._exit` at committed boundaries, then expires only its owned leases and uses the real stale-job sweep and
replacement worker. The harmless file sink proves no repeated external effect. The tool-result case retains Redis
for connected/cursor-reconnected readers; the prepared case retains expired-journal snapshot recovery. Provider
transport remains scripted and no paid provider or fleet rollout is claimed.


## Ordinary foreground joins

Migration `0430_foreground_continuation` adds an independent recovery ticket for an ordinary root; it does not fabricate
an approval or reuse an approval foreign key. With `AGENTFLOW_FOREGROUND_STEP_RECOVERY_ENABLED=true`, a completed tool
round can certify its accepted root frame only after every branch has a canonical terminal result and no generated
request remains unjoined. Completed parallel joins are supported; interrupted/partially completed branches are not.
The next model round invalidates the safe phase before any preparation or provider dispatch. An absent result or an
interrupted model dispatch is never evidence that it is safe to repeat a paid request or side effect.

The recovery job defers while the original root lease is live. Adoption requires the exact expired owner generation,
matching run actor and writer, matching recovery ticket, a bounded generation lineage, and drained old persistence
intents. Only that positive ticket permits its old admitted outbox intents to drain after expiry. The successor installs
a new writer in the same transaction; neither the expired API nor another worker can continue writing. Explicit Stop,
newer user input, unavailable agents, changed saved definitions and revoked tool/child authority remain authoritative.
The normal Agent preparation, frozen model policy, funding admission, consumed turn budget, history loader and canonical
chat finalizer own the resumed turn. A subsequent new approval transfers through the same approval handoff with its
ordinary recovery ticket recorded as source evidence.

A cooperative task interruption at a certified join also preserves the turn for recovery after normal cleanup, provided
no explicit cancellation token or owner-scoped Stop is present. Cleanup expires the exact predecessor rather than sealing
a cancelled run or a terminal stream. Interruption after the next dispatch remains an unknown outcome and is not replayed.
This is bounded checkpoint recovery, not a guarantee that every crash or deployment resumes every run.

Recovery stores no bearer. A selected/reachable `auth="user"` catalog retains synchronous live semantics and records
`foreground_recovery={"status":"unavailable","reason":"credential_capability"}` instead of receiving a recovery ticket.
Service, internal-proxy and auth-free synchronous tools remain eligible: `supports_async` controls independent nonblocking
dispatch, not execution inside a recovered Agent. Approved bodies likewise keep their original blocking execution mode.
Enable capture only after all orphan readers, workers and stream owners include migration 0430 support. For rollback,
disable capture and drain accepted recovery/approval jobs before removing compatible readers; retain the additive table.
