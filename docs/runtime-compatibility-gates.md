# Runtime compatibility removal gates

These are retained readers for existing persisted work, rather than alternative
formats for new producers. The review IDs below track their removal gates.
A date or a source-branch inventory cannot establish that a retained payload or
an older worker has disappeared. Until the corresponding evidence is reviewed,
keep the reader and its strict validation. No fleet inventory or activation is
claimed by this document.

| Review | Retained contract | Evidence required before removal |
| --- | --- | --- |
| ASYNC-01 / LOOP-24 | `execution/root_turn.py` claims the former Redis root lock for the same 60-second period as the PostgreSQL lease. | Inventory actual API and worker images, drain every Redis-only writer, and verify every remaining writer uses the fenced lease. See [root-turn ownership](root-turn-ownership.md). Redis failure does not coordinate with old Redis-only writers. |
| LOOP-24 | `execution/runtime_context.py` ignores the three named retired runtime fields when restoring queued snapshots. Fresh tool calls reject those fields; new snapshots omit them. | Inventory retained queued, parked, approval-waiting and operator-replayable snapshots, including archived payloads that can be restored. Convert them with validated, versioned semantics or retain an archive reader. Stopping new writes alone is insufficient. Never restore the retired approval channel as decision authority. |
| LOOP-24 | `agentflow_core/bundled/agents/_models.py` reads turn-budget checkpoint versions 1–5; the producer writes version 5. Version 5 preserves a delegated first-round pre-output refund at turn zero; older versions require a positive model round. Granted historical reflection turns remain in the admitted base cap, while retired counters are validated. | Convert every resumable checkpoint while preserving its admitted limits, consumed turns and extension counters; qualify waiting/retry/operator replay and retained archive reads. Do not reset counters or reinterpret an old checkpoint as a fresh turn. |
| LOOP-24 | `execution/scoped_runtime.py` accepts the exact historical root `general.show_reasoning` field and projects it to `settings.general.showReasoning`. | Canonical producers deployed, all retained scoped overrides converted and replayed successfully, and the old shape absent from restorable payloads. Unknown fields remain invalid during the transition. |
| LOOP-24 | `execution/scoped_runtime.py` reduces historical signed resource bindings when an effective projection is absent. | Canonical issuers deployed, all old tokens expired or revoked, and retained signed job snapshots either reissued through their authority owner or served by a versioned reader. Preserve resource add/override/remove and empty-policy semantics. Do not silently rewrite signed claims. |

For each removal, record the candidate/image versions, inventory scope, oldest
retained payload/version, conversion or expiry receipts, and replay results in
the change review. Rollback must retain the schemas and readers needed by work
already accepted by the newer version. A missing receipt leaves the gate closed;
it does not authorize deleting pending work.

## Run-local state and progress compatibility

Conversation creation, starting a turn in an existing conversation, and regeneration
have separate typed operations (API-10). Regeneration uses the accepted input's
original selection and explicit override intent under the caller's current authority;
failed-turn retry retains its separate immutable admission contract. The existing
chat request remains a compatibility surface for ordinary turns, regeneration,
explicit failed-turn retry and compare variants, with invalid control combinations
rejected before effects. Origin-keyed references remain accepted through that surface,
with target existence and access checked after resolution. The SDK exposes the narrow
turn operations while retaining the published chat convenience methods.

Tool construction has one signature contract (TOOL-13), whether reached through
the decorator or direct `Tool(...)`: no `**kwargs`/legacy hidden runtime
parameters, and any runtime injection is a required keyword-only
`ToolRuntimeContext`. Remove `strict_runtime_contract=True` from Python callers;
there is no loose opt-out. Constructor `args_schema`, `verbose`, `timeout` and
`enable_metrics` remain explicit options. Persisted JavaScript tool JSON schemas and queued
tool-call arguments retain their formats and validation. This is a source
authoring change; consumer code using the removed flag must be updated before
adopting this Core version.

`Agent.with_runtime_tool_catalog()` isolates the tool manager, candidate catalog
and lazy child roster. Definition-loading memos and their locks stay shared, so
concurrent eligible child loads coalesce. A memo hit never grants eligibility:
the current run's manager or child roster must allow that child first. This
preserves extension subclasses and avoids rebuilding shared definition services
for each run; it is not a new immutable `AgentDefinition` API (LOOP-32).

Sub-agent progress retains its existing wire events and declared phrase
rotation (LOOP-23). The producer owns and closes the inner agent iterator in the
same task, which preserves context ownership. Its output queue holds at most
200 events; the independent phrase emitter retains its existing eight-event
bound. A paused reader backpressures model/tool output. Closing the reader
cancels and joins the producer without waiting to enqueue a completion sentinel
into a queue nobody drains. Moving rotation to clients requires a separately
qualified SDK/UI contract and is not part of this change.

## Approval administration

The Python and TypeScript SDKs expose pending and individual approvals, bulk decisions, dashboard summaries
and tool statistics. Bulk decisions accept 1–100 distinct request IDs. Validation happens before the first
decision. An administrator must still own each approval they decide. Approval expiry runs in the application
reaper. The former manual `POST /api/v1/approvals/cleanup-expired` trigger has been removed.
