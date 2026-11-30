# Sleep-time maintenance containment

Sleep-time memory extraction and Wiki curation can amplify a missing embedding
price into repeated paid work. Admission controls validate the memory embedding
model's effective, scope-bound rate card before either maintainer runs. Pending-work
scheduling, evidence-based claim reconciliation and generic no-progress retry
bounds are described in [durable progress](maintenance-progress.md): the recovery
scan selects only conversations that durably have pending, unclaimed work, and a
pre-epoch conversation enrolls at the epoch boundary on its next activity.
Restarting a process clears the pricing circuit but does not clear an interrupted
durable claim; follow the reconciliation procedure there.

## What each reviewer retains

Memory retains an independently useful fact about helping the user. For example,
a deadline the user owns is eligible for archival memory. The Wiki curator
maintains the project's decision history and working procedures on its canonical
page. Saving one fact during a turn leaves the rest of the transcript eligible
for review. Each curator advances its own checkpoint. They can reuse transcript
input when the owner, partition and sequence range match.

## Pause and drain

Apply both settings to every API and worker process that can schedule sleep-time
maintenance in the affected environment:

```dotenv
AGENTFLOW_SLEEP_TIME_ENABLED=false
AGENTFLOW_SLEEP_TIME_RECOVERY_ENABLED=false
```

Values must be exactly lowercase `true` or `false`; invalid values fail startup.
Both default to `false`, so a deployment that omits either setting fails closed.
They are read at process startup, so changing deployment configuration requires
the normal approved rollout/restart. Use graceful draining: these admission
controls do not cancel an already dispatched provider request or disable its
usage settlement. Do not force-kill workers to implement a pause.

The first switch prevents event admission and debounced work. The second
independently disables the recovery scan: with it set to
`true`, a tick requeues conversations whose durable progress is genuinely behind,
which is real paid work. Admission is also checked between
memory and Wiki work. Pausing does not delete conversation
parts, clear checkpoints, alter user memory preferences, or change chat access.
Pending work is retained as conversation data, not a new durable job queue.
The existing checkpoint cache can expire during a pause; retaining conversation
data does not guarantee exactly-once replay.

Check each deployment environment independently. Record each environment's
extension/core revision, API/worker roles, rollout status, and effective settings;
an updated core checkout alone is not proof that a deployed extension includes
these controls. After draining, confirm no new sleep-time memory or Wiki provider
attempts start. Already-started attempts must still settle. Other workloads can
continue spending, so compare maintenance-attributed attempts rather than only
total service cost.

## Repair pricing before resuming

On missing pricing, `sleep_time.pricing_blocked` records the tenant and model
once per process. Further maintenance for that tenant is blocked in that process
until repair and restart. This is a local circuit, not a distributed lock: all
replicas must receive the pause and repair. Do not repeatedly restart an
unrepaired worker, which clears its circuit and repeats the failing preflight.

The canonical registry includes OpenAI embedding input prices and materializes
them into provider rate cards even when the chat availability list omits them.
Rates are USD per million input tokens: `text-embedding-3-small` 0.02,
`text-embedding-3-large` 0.13, and `text-embedding-ada-002` 0.10, verified against
the official [small](https://developers.openai.com/api/docs/models/text-embedding-3-small),
[large](https://developers.openai.com/api/docs/models/text-embedding-3-large), and
[ada](https://developers.openai.com/api/docs/models/text-embedding-ada-002)
model pages on 2026-09-07. Embeddings have no output-token meter.

Use the existing provider catalog refresh and rate-card persistence lifecycle;
do not bypass it with a LiteLLM fallback price or an ad hoc scope assignment.
Confirm the refreshed effective card for the credentials' billing scope contains
an `embedding` input entry for `openai/text-embedding-3-small`, the pinned memory
model. A global registry entry alone is insufficient. Scope authorization and
the single funding source remain unchanged. See
[provider pricing verification](provider-pricing-verification.md) for independent
provider receipt and persistence checks; a passing unit test is not invoice or
live billing proof.

## Resume conservatively

Before deploying a build that removes maintenance admission control, set both
`AGENTFLOW_SLEEP_TIME_ENABLED=false` and
`AGENTFLOW_SLEEP_TIME_RECOVERY_ENABLED=false`, then drain or restart every
replica so no capped and uncapped workers overlap. Record the pending
`conversation_maintenance_progress` backlog before rollout. During rollout,
monitor `sleep_time_provider_dispatch` by tenant and operation; the historical
`Maintenance` usage bar is not a valid post-rollback dispatch signal because
new work is attributed to MainAgent or the reviewed agent.

1. Keep recovery disabled while repairing and validating the effective card.
2. For an approved small environment/cohort, restart repaired processes with
   `AGENTFLOW_SLEEP_TIME_ENABLED=true` and
   `AGENTFLOW_SLEEP_TIME_RECOVERY_ENABLED=false`.
3. Observe new activity, successful progress, missing-pricing events, maintenance
   attempts, and attributed spend. A new event can still expose pending history
   for that conversation; this setting does not impose a per-conversation budget.
4. If pricing failures or repeated unchanged work return, pause again. Keep
   historical recovery disabled until the resumed cohort is proven, or until a
   separately reviewed bounded recovery procedure is approved. When resuming
   recovery, lower the per-tick ceiling first: set the
   `sleep_time_memory_recovery` job config key `scan_limit` for that tenant. It
   caps how many pending conversations one tick may requeue; it is not a budget,
   and the scan will return to the remainder on later ticks.

Do not clear Redis checkpoints, broadly reactivate old conversations, or treat
the reserved recovery flag as a repair mechanism. These controls contain missing
pricing and permits an operational pause. Generic failure retry is bounded per
conversation operation by the no-progress streak and backoff; there is no
per-workload maintenance budget.

`0228_drop_maintenance_workload_budget` removes the unused maintenance-budget
tenant-config column, constraint, and partial usage index that
`0223_maintenance_workload_budget` added. `Maintenance` remains a reserved
attribution name so historical usage rows cannot be absorbed by a new tenant
agent.
