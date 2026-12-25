# AgentFlow Memory System Design

Status: working design reference; workstreams 1 through 6 have initial implementations in this checkout, with semantic contradiction resolution still deferred.

Last updated: 2026-11-02

This document records the memory model, the decisions made during the audit,
the deliberately deferred work, and the acceptance criteria for the next
implementation steps. It is intentionally biased toward the smallest system
that preserves correct behavior and makes failures observable.

## Goals

The memory system should:

1. Give the model relevant durable context without silently presenting known-
   stale or deleted facts as current.
2. Keep high-value context small enough to inject reliably into every model
   call.
3. Preserve enough evidence to explain what the model actually saw at any
   point in a conversation.
4. Support both facts shared across a user's agents and facts private to one
   user-agent relationship without confusing their ownership.
5. Prefer explicit, recoverable behavior over hidden truncation, speculative
   deduplication, and background magic.

Non-goal for this iteration: lessons about tool or sub-agent usage, skill
scoping, or cross-user operational memory. That entire tooling-to-memory design
is deferred.

## Vocabulary and boundaries

| Concept | Role | Runtime behavior |
| --- | --- | --- |
| User core memory | Small, high-confidence facts about the user that are broadly useful | Eligible for automatic prompt injection, subject to a strict budget |
| Agent core memory | Small, high-confidence facts specific to one user-agent relationship | Eligible for automatic injection only in that relationship |
| Archival memory | Specific durable facts that may be useful but are not worth injecting every turn | Retrieved with `recall_memory` when relevant |
| Conversation history | Short-term evidence from the current conversation | Rebuilt, compacted, and persisted as conversation state; not a durable memory type |
| Past-conversation recall | Searchable evidence from prior conversations | Retrieved on demand; not automatically promoted to memory |
| Structured profile/settings | Facts already represented by an authoritative product field | The memory prompt should tell the model that some information is captured elsewhere and should not be duplicated as memory |
| Knowledge base | Curated or uploaded reference material | Retrieved as knowledge, not treated as a personal memory |

Core and archival memory are two delivery tiers for durable memory, not two
independent truths. A fact should have one canonical memory record and one
current status. Moving a fact between tiers should change retrieval eligibility,
not create a second competing copy.

Memory ownership is explicit:

- User scope is shared by that user's agents.
- Agent scope belongs to one user-agent pair.
- Cross-user agent or skill memory is not defined yet and remains deferred.
- Conversation and prompt state are execution artifacts, not shared memory.

## Decisions made so far

### 1. Prompt history is the initial observability mechanism

Do not add a separate `memory_mutation` event for v1.

AgentFlow already has a PostgreSQL request-snapshot path. Assuming the capture
is present for the invocation and contains the exact rendered messages sent to
the model, the persisted invocation is the authoritative answer to “what did
the agent see?” It also preserves the old prompt after a memory is deleted,
expired, or superseded.

The runtime rule should therefore be:

1. Build the memory block from the current active rows for every new model
   invocation.
2. Persist that exact invocation prompt unchanged.
3. Never rewrite an earlier invocation when memory changes.
4. Let the next model invocation see the new current state.

This gives the desired split: old calls remain traceable, while future calls do
not inherit a stale conversation-pinned memory block.

`agentflow_core/request_capture.py` captures every tenant-scoped
chat-completion and Responses API dispatch made inside a root turn or claimed job
(or with no conversation), including delegated calls; conversation-bound calls made
outside any turn (title generation, topic labelling) record only their usage event.
It stores the exact redacted provider request in a content-addressed blob alongside
the system/developer and tool blobs.
The debug read path also supports older rows containing inline requests. Migration 0386 adds the
nullable provider-blob reference and builds its retention index concurrently. Deploy the schema before
upgrading workers. During a mixed-version rollout, older debug readers can omit the new blob from
their view. The foreign key protects it if an old reaper tries to sweep it. The new reaper retries
retention on its next scheduled run. Retain this schema on application rollback. Root
calls retain the capture-time history-fidelity check; delegated calls persist an
explicit `history_scope: delegated` field so the read path knows that root
history reconstruction is unavailable rather than claiming a false match.

Therefore the v1 decision is: do not create a `memory_mutation` event stream.
The durable model-call record contains the redacted provider request (or an
explicit unavailable status), model/provider metadata, capture status, and the
invocation time. Fixing that invocation record remains simpler than adding a
second memory-specific event stream.

### 2. The current conversation-pinned memory snapshot is not the runtime source of truth

The current implementation stores a conversation-start snapshot and then adds a
delta for rows updated after that snapshot. The relevant paths are:

- `agentflow_core/prompts/user_memory.py` — renders the current active core rows.
- `agentflow_core/app/endpoints/chat_preparation.py` — persists the unrelated conversation-start
  task snapshot and its metadata.
- `agentflow_core/memory/memory_service.py` — deletes memories and invalidates
  the prompt cache.

That delta model cannot naturally represent “this previously injected memory
was deleted” or “this memory is no longer eligible.” It can therefore leave a
stale fact in the conversation's pinned system context. The request-snapshot
read path does not change this runtime behavior; it helps inspect an already
sent request but does not update a prompt that is about to be reused.

The low-complexity correction is to stop using the conversation-pinned memory
snapshot as the source for a new model call. A new call now queries active core
memories and renders them from current state. The memory snapshot metadata and
delta block are no longer used for runtime memory assembly; old conversation
metadata, if present, is ignored rather than migrated or replayed.

This does not require mutating an in-flight system prompt. A model invocation
is immutable once composed. If a tool call causes a memory mutation, the next
model invocation rebuilds its context. The current invocation completes with
the prompt it was given, and that prompt remains available for inspection. The
active run-state system-message list is updated in place after a refresh so a
later tool-loop call cannot accidentally fall back to the earlier prompt.

### 3. Core overflow must be explicit and recoverable

The first overflow message will be:

> N additional user core memories are stored but omitted from this context due to the memory budget. Call recall_memory with a focused query to retrieve them if you believe they may be relevant.

There must be no silent omission. The renderer should report the number of
stored eligible memories that did not fit, while preserving the rows selected
by the current deterministic database ordering. The note is a recovery
affordance, not a claim that the omitted memories are relevant.

The initial implementation should keep the policy simple:

- Increase the current core budget to a useful, measured limit.
- Render as many deterministically ordered memories as fit.
- Append the exact omission notice when at least one eligible memory was left
  out.
- Make `recall_memory` the only expansion path.

The same mechanism will eventually need an agent-core variant. The wording
above is the decided contract for user core memory; the scope-specific wording
should not be invented ad hoc by each caller.

### 4. Duplicate and opposite handling: start with lower-hanging fruit

Do not add an LLM adjudicator in the first pass. It adds latency, cost, a new
failure mode, and a difficult-to-explain decision boundary before the basic
lifecycle is correct.

Initial work should focus on deterministic hygiene:

- Reject empty or obviously malformed memories.
- Preserve one canonical record when the same memory is re-saved through an
  exact same-content match.
- Refresh recency and provenance for repeated core facts; preserve the original
  source and lifetime when an archival fact is repeated.
- Keep deleted rows out of active retrieval and prompt injection.
- Keep a changed fact as a new state transition rather than pretending it is a
  duplicate when the text materially differs.

The initial contradiction policy is now explicit in both sleep-time prompts:

- An explicit current-user statement outranks an older stored memory.
- A clear correction updates the matching reviewed row rather than adding a
  second fact; deletion is reserved for a contradicted fact with no replacement.
- Ambiguous conflicts are left unchanged rather than being resolved from
  assistant speculation or an inference.
- Facts that can both be true at different times remain archival, with dates and
  `valid_until` when appropriate.
- Both sides of an unresolved contradiction must never be stored as core.

This is a decision policy, not semantic contradiction detection. “I live in
Boston” and “I live in New York” still require the model to identify the matching
row and the user's explicit correction. The database does not infer opposites,
and no cosine threshold is used to overwrite one fact with another.

### 5. Sleep-time review should use a large window

The earlier 2,000–4,000-token interval is not the desired direction. The
preferred design is a substantially larger bounded review window, potentially
around 100,000 tokens, so sleep-time processing can reason over a meaningful
conversation segment instead of repeatedly making tiny local decisions.

The 100k figure is now the maximum review window, not a minimum conversation
size or trigger threshold. A conversation with 2,000 tokens should still be reviewed;
the collector processes all eligible unprocessed content available at that
point rather than waiting for the conversation to grow.

The simplest trigger policy is:

- After a completed turn, schedule one debounced background collection for the
  conversation.
- If the conversation remains active, impose a maximum delay or turn count so
  collection cannot be postponed forever by continuous activity.
- Coalesce duplicate pending jobs for the same conversation.
- Read from the last successful collection watermark through the newest
  persisted complete turn, capped at the review window (initially around 100k
  tokens).
- Advance the watermark only after collection succeeds. A failure leaves the
  same range eligible for retry, so background work cannot lose information.

The exact debounce, maximum delay, input construction, model cost, and behavior
when a conversation exceeds the window remain tuning questions. They are not
the semantic contract. The design constraint is now:

> Optimize for a large coherent review window, not frequent small token slices.

This should be designed after the active prompt lifecycle is corrected. It
must remain an asynchronous optimization: failure or delay in sleep-time work
cannot make the current conversation lose information or require a successful
`save_memory` call to be durable.

### 6. Core/archival overlap uses a narrow prompt rule

The memory maintainer prompt does not teach the agent the product's internal
settings or storage taxonomy. It states that information AgentFlow already
captures elsewhere should not be duplicated as a memory.

The prompt does not enumerate fields the model cannot see or maintain. The
runtime owns those boundaries; the model receives only the behavioral
instruction to avoid duplicating already-captured information.

## Work plan

| Order | Workstream | Initial outcome |
| --- | --- | --- |
| 1 | Prompt freshness and traceability | Current active memory is rendered per model invocation; old prompts remain immutable and inspectable |
| 2 | Core budget and progressive disclosure | Implemented: bounded core block plus explicit omission count and `recall_memory` recovery |
| 3 | Lifecycle hygiene | Initial deterministic duplicate handling, expiry eligibility, deletion exclusion, and recency refresh implemented; remaining edge cases are tracked below |
| 4 | Contradictions | Initial evidence/precedence policy in sleep-time prompts; semantic detection and conflict history remain deferred |
| 5 | Sleep-time collection | Implemented: 100k maximum review window with debounced collection for shorter conversations; watermark and retry edge cases remain tracked |
| 6 | Core/archival prompt boundary | Implemented: prompt says not to duplicate information AgentFlow already captures elsewhere |
| 7 | Tooling and sub-agent lessons | Deferred entirely for now |

## Workstream 1: prompt freshness and traceability

### Recommended behavior

For each model invocation, compose the memory context from active rows at that
invocation boundary. A deleted, expired, or otherwise ineligible row is absent
from the new context. The invocation record is then written with the exact
prompt that was sent.

Do not add mutation events merely to make the next prompt correct. A mutation
event would be useful later for a separate question — “why did this row change,
and what evidence caused it?” — but that is not required to prevent stale
memory from reaching future model calls.

### Important boundary

The rule is per model invocation, not per HTTP request. A tool loop may contain
multiple model calls. If a tool changes memory, the next model call must run
the current-memory render path. It is acceptable for the already-started model
call to retain the prompt it was given; it is not acceptable for the next call
to reuse that prompt indefinitely.

### Acceptance criteria

1. Invocation A includes memory M, and its persisted exact prompt includes M.
2. M is deleted, expires, or is made ineligible.
3. Invocation B in the same conversation does not include M.
4. Invocation A remains unchanged and queryable with M present.
5. A tool-loop follow-up call uses current memory rather than the old prompt
   snapshot.
6. No `memory_mutation` event is required for these guarantees.
7. If exact prompt persistence is disabled or fails, that status is visible; the
   system does not claim that historical reconstruction is complete.

### Implementation shape completed for workstream 1

- `user_memory` is registered as a no-cache block and reads active core rows
  on every render.
- Conversation metadata is no longer consulted for memory rendering, and chat
  preparation persists only the unrelated task-count snapshot.
- The `user_memory_delta` block and automatic memory re-pinning path are gone.
- `user_memory` is read once per conversation agent scope, when that scope's
  system prompt is first rendered; the rendered system prompt is stored
  (`conversation_system_prompts`) and every later request in the conversation
  sends it unchanged. Memory written during the conversation reaches the model
  through its own memory tool calls and results; memory changed elsewhere is
  read by the next conversation.
- A memory read failure at that first render fails the request; a prompt
  without its configured memory is never stored.

The request-snapshot path now covers root and delegated calls and records the
provider request before provider output can advance the conversation. The
remaining limitation is that capture can still be disabled globally or fail as
telemetry; those cases are logged rather than allowed to break the model call.

## Workstream 2: core budget and progressive disclosure

The core budget is initially 20,000 rendered memory characters. The write path
enforces that cap independently for each scope: user core is shared across the
user's agents, while agent core is bounded for the active user-agent
relationship. The database write transaction takes a per-user advisory lock,
rechecks the final active core set, and rejects the whole write when it would
exceed the cap. A rejected promotion or update leaves existing rows unchanged.

At render time, the same 20,000-character row budget is shared by user core and
active-agent core. User rows are considered first because they are cross-agent
facts; each scope keeps database ordering (core first, then most recently
updated, with the ID as a deterministic tie-breaker). Rows are included only
when their complete content fits. A row is never partially shown.

When rows do not fit, the renderer appends an explicit omission notice with the
count for that scope. The notice is fixed control text and is not charged
against the memory-row budget. The user notice is the following exact contract:

> N additional user core memories are stored but omitted from this context due to the memory budget. Call recall_memory with a focused query to retrieve them if you believe they may be relevant.

Agent scope uses the same wording with “agent core memories.” `recall_memory`
now returns core rows as well as its ranked archival results, so the stated
recovery path is real. Core rows are bounded and returned as a small explicit
expansion; the query continues to rank archival recall.

This deliberately does not add semantic ranking or an adjudicator for core
rows. The first pass preserves the existing database order and makes overflow
visible. Ranking, contradictions, and more selective core recall remain later
optimization/design work.

## Workstream 3: lifecycle hygiene

The initial deterministic slice is implemented:

- Archival recall and sleep-time candidate selection exclude deleted and
  expired rows. Exact archival adds only reuse active rows with the same owner,
  partition, scope, agent, kind, content, expiry, and embedding model. Reusing a
  row preserves its source and expiry. A similar embedding never authorizes an
  overwrite; changes to existing facts require an explicit update.
- Exact same-content core adds coalesce within the same owner, scope, agent,
  and kind. The database transaction preserves the existing row ID, refreshes
  `updated_at`, and records a new source conversation when one is supplied.
  The same rule applies to single-row writes and memory batches.
- A single core edit (`save_memory` correction, `PATCH /memories/{id}`) that
  would repeat another core row of the same owner, scope, and agent is refused
  with the other row's id (`PATCH` answers 422 `memory_invalid`; 409
  `memory_conflict` means only that the row changed since it was read). In a maintenance batch, exact same-content core
  updates coalesce: the explicitly updated row remains canonical and the
  pre-existing duplicate is deleted in the same transaction. A batch rejects multiple
  explicit core updates that would converge to the same key rather than
  guessing which row's provenance should win.
- Core and archival dedup never cross user/agent scope boundaries. No content
  normalization or new semantic threshold was introduced for core rows.
- Exact duplicate lookup and writes share one transaction and the existing
  per-owner/scope/agent advisory lock. Exact duplicates within one add batch also
  share a row. A memory batch makes one duplicate lookup and one embedding
  UPDATE however many adds it carries, and no vector probe.
- Whitespace-only archival recall queries are trimmed before reaching the FTS
  branch, so the documented empty-query view-all behavior is consistent with
  the actual SQL bind.
- `save_memory` accepts timezone-qualified archival expiry (`valid_until`). A
  correction is the same tool with `memory_id` + `expected_updated_at`, the
  recalled `updated_at` unchanged (every memory timestamp the tool and the
  `/memories` routes return is ISO 8601 UTC ending in `Z`): it
  rewrites one recalled row without changing its kind or ownership. Omitting
  `valid_until` preserves the expiry, a new `valid_until` changes it, and
  `clear_expiry=true` deliberately clears it. Recall exposes expiry alongside
  each memory. There is no near-duplicate "merged" outcome: saving changed text
  without `memory_id` adds a second memory.
- The background maintainer receives temporary memory numbers, resolved to the
  reviewed rows by the harness. Action-specific schemas and server validation
  reject unreviewed or wrong-scope targets. Updates preserve expiry by default;
  changing or clearing it requires `set_valid_until=true`.
- An explicit `save_memory` leaves the full pending transcript eligible for review. The
  reviewer sees the current memories, and an exact duplicate add reuses the existing row.
  An explicit `forget_memory` suppresses the next review to protect the user’s deletion.

The remaining lifecycle gaps are deliberate and visible:

- Existing duplicate rows are not backfilled or merged.
- Near-duplicate archival facts remain separate unless the maintainer explicitly
  reconciles them. Exact add deduplication is not a global uniqueness constraint:
  explicit archival updates can converge on the same content, and add/update
  batches do not silently redirect adds onto touched targets.
- Source chronology and stale-snapshot checks remain separate follow-up work.
  This pass does not make last-writer-wins maintenance safe against delayed old
  evidence or prevent replay from recreating a forgotten fact.
- Structural validation does not guarantee the maintainer chooses the right
  semantic operation. Live acceptance of #1784 caught incorrect cancellation
  deletion, duplicate correction writes, and non-expiring temporary facts. Tool
  and maintainer guidance now distinguishes new facts, same-row corrections,
  explicit forgetting, and actual expiry. Successful reruns are bounded evidence,
  not a mechanical guarantee of semantic tool selection.
- Write-time core caps are enforced independently per scope. Rendering still
  applies one shared cap to user plus active-agent rows, but the database does
  not yet enforce the stronger invariant that every possible user-agent pair
  fits that shared cap. Enforcing that invariant would require coordinating
  shared user-core writes with every agent scope; keep this as a measured
  follow-up rather than adding that coupling now.
- List/count and active recall exclude expired archival rows. Get-by-ID still
  permits inspecting or explicitly renewing an expired row. If the product wants
  a separate expired-memory management view, that should be an explicit API
  contract rather than a silent filter change.

## Workstream 4: contradiction policy

The first contradiction slice is intentionally prompt-level. Sleep-time already
receives the current conversation and active memory rows with temporary memory
numbers that the harness resolves to stable row IDs, so it can preserve one
canonical row when the user clearly corrects a fact. The
policy gives current explicit user evidence precedence, rejects ambiguous changes
by omission, and keeps temporal coexistence in archival memory.

There is no semantic opposite detector, confidence score, conflict table, or
adjudicator. Those would add complexity before we have observed enough real
contradiction cases to define their contracts. The remaining gap is to measure
whether the model follows this policy and, if not, add the smallest evidence
record or validation boundary that addresses the observed failure.

## Workstream 5: sleep-time collection

Sleep-time uses a 100,000-token maximum review window. This is a cap on the
transcript passed to the maintainer, not a trigger threshold: the existing
30-second debounce schedules review after a completed run, and a conversation
with one substantive user/assistant turn is eligible once two new substantive
parts exist. Tool, sub-agent, system, reasoning, and partial streaming parts
remain excluded from the review text.

The scheduler debounces concurrent requests. Each curator checkpoints the highest
processed root-part `seq` in PostgreSQL and reads the next unprocessed root-part range,
so a 100k window cannot mark an older omitted prefix as complete. Transient
failures restore the checkpoint so a later scheduled run can retry. A bounded
follow-up schedules another review when more parts remain, and the recurring
`sleep_time_memory_recovery` job requeues settled conversations after a process
interruption. If the first unprocessed substantive part alone exceeds the review
window, it is included once and head/tail truncated so the watermark can advance
instead of retrying the same part forever. Edits to already-processed parts remain
outside the watermark model and are intentionally not treated as new evidence.

The transcript window and the archival-retrieval query have separate limits. The
full review window is not sent directly to the embedding provider: the
conversation query is capped at 8,000 tokens before nearest archival candidates
are selected, below the default `text-embedding-3-small` provider limit. This
prevents a larger review window from turning candidate retrieval into a provider
input error.

## Workstream 6: core/archival prompt boundary

Both sleep-time prompt variants tell the maintainer not to save information
AgentFlow already captures elsewhere. The rule deliberately does not name
internal settings or fields: those boundaries belong to the runtime, and the
maintainer only needs to avoid creating a duplicate memory.

## Open questions and deliberate deferrals

- Do we need immutable historical versions of memory rows, beyond the prompt
  records? Not for the first lifecycle fix. Revisit if “why did this memory
  change?” becomes a product or support requirement.
- What should happen when a fact is updated but the old version was never
  shown to a model? Prompt history cannot answer that; a future memory-version
  or mutation audit may be warranted then.
- What ranking function should choose which core memories fit the budget?
  Start with the existing deterministic ordering and measure before adding
  another model.
- What exact budget should the larger core limit use? Increase it first, then
  measure prompt size, latency, and retrieval fallback rate.
- How should semantic opposites be detected, represented, and audited beyond the
  initial prompt policy? Deferred; do not silently treat opposite facts as
  duplicates.
- How should the 100k-token sleep-time window and background schedule be tuned
  in production? The initial implementation keeps the existing 30-second
  debounce, two-substantive-part gate, Redis/local sequence watermark, bounded
  follow-up, and scheduled recovery sweep.
- How should memory relate to skill files, shared tool lessons, or cross-user
  agent knowledge? Deferred entirely.

## Implementation guardrails

- Do not silently omit eligible memories; emit the omission count and recovery
  instruction.
- Do not rewrite historical model prompts.
- Do not use a similarity threshold as a contradiction resolver.
- Do not require a successful background sleep-time pass for current-turn
  durability.
- Do not make the agent reason about internal settings fields it cannot see.
- Do not introduce a mutation event stream until a concrete observability
  requirement cannot be met by persisted model prompts and current memory row
  metadata.


## First-pass regression coverage

- Separate facts with identical embeddings survive both single and batch adds.
- Concurrent exact adds share a row, and archival reuse cannot replace source,
  timestamp, or expiry. Different agents, partitions, lifetimes, and embedding
  models stay separate; an add never revives an expired row.
- Through `save_memory`: a correction preserves expiry, a past expiry removes
  the memory from recall, and `clear_expiry` restores it.
- Maintainer responses cannot target unreviewed rows or change their scope; an
  ordinary content correction preserves expiry.
- A one-memory and twenty-memory archival add batch have the same SQL round-trip
  count.
