# Sleep-time maintenance containment

Sleep-time memory extraction and Wiki curation can amplify a missing embedding
price into repeated paid work. ES-290 adds admission controls and validates the
memory embedding model's effective, scope-bound rate card before either
maintainer runs. This provides containment; pending-work scheduling remains ES-292.
ES-293 adds the evidence-based claim reconciliation and generic no-progress retry
bounds described in [durable progress](maintenance-progress.md).

The stacked ES-291 change adds [durable progress](maintenance-progress.md).
With that change installed, restarting a process clears the pricing circuit but
does not clear an interrupted durable claim; follow its reconciliation procedure.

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

The first switch prevents event admission and debounced work. The recovery flag
is reserved: setting it to `true` cannot enable recovery before ES-292 provides
durable, bounded pending-work scheduling. Admission is also checked between
memory and Wiki work. Pausing does not delete conversation
parts, clear checkpoints, alter user memory preferences, or change chat access.
Pending work is retained as conversation data, not a new durable job queue.
The existing checkpoint cache can expire during a pause; retaining conversation
data does not guarantee exactly-once replay.

Check dev, prod, dev-next, and prod-next independently. Record each environment's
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

1. Leave the reserved recovery flag disabled while repairing and validating the effective card.
2. For an approved small environment/cohort, restart repaired processes with
   `AGENTFLOW_SLEEP_TIME_ENABLED=true` and
   `AGENTFLOW_SLEEP_TIME_RECOVERY_ENABLED=false`.
3. Observe new activity, successful progress, missing-pricing events, maintenance
   attempts, and attributed spend. A new event can still expose pending history
   for that conversation; this setting does not impose a per-conversation budget.
4. If pricing failures or repeated unchanged work return, pause again. Recovery
   remains unavailable until ES-292 supplies durable, bounded pending-work scheduling.

Do not clear Redis checkpoints, broadly reactivate old conversations, or treat
the reserved recovery flag as a repair mechanism. This change contains missing
pricing and permits an operational pause. Generic failure retry is now bounded
per conversation operation by the ES-293 no-progress streak and backoff, but
neither change enforces the workload budgets planned in ES-294.
