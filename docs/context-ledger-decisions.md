# Context ledger decisions

This document records the outcomes of a context-management audit. It separates verified fixes from experiments that still
need production evidence. It is not a rollout plan and does not authorize a
deployment.

## Verification outcomes

| Item | Outcome |
|---|---|
| A1 | Measured. A seven-turn attributed run on 2026-08-23 against `890554a0d`, model `anthropic/claude-haiku-4-5-20251001`, driven through `LiteLLMService.create_chat_completion` (script [a1_history_cache_attribution.py](https://github.com/esconsulting-io/agentflow/blob/f5afb7dc39f3d87303e00677d286aefe35283feb/scripts/experiments/a1_history_cache_attribution.py) at commit `f5afb7dc39`; the raw capture is not checked in, the numbers below are the record). Two arms of 14 requests each, differing only in whether the trailing runtime-context system message is rebuilt per request. With the per-request datetime (production behaviour) `cache_read_input_tokens` was 10,325 on all 14 requests — exactly the tools plus static `system[0]` prefix — while `cache_creation_input_tokens` rose from 473 to 1,422 as history accumulated. With the trailing message byte-frozen, reads grew 10,325 → 10,798 → 10,982 → 11,130 → 11,290 → 11,461 → 11,597 on the post-tool-result request, and 10,325 for four turns then 11,242 → 11,409 → 11,570 on the turn-opening request, which is where the prior-turn anchor becomes eligible after four completed user turns. Per-block attribution puts the first divergence between consecutive requests at `system[1]` — the hoisted `<request_context><datetime/></request_context>` block — on 11 of 13 consecutive pairs in the per-request arm; the remaining 2 pairs fell inside the same wall-clock second, diverged in the message tail instead, and still read nothing beyond the static prefix. All 13 divergences in the frozen arm were in the message tail. The trailing runtime datetime therefore defeats cross-turn history-cache reads while leaving the tools and static-system breakpoints intact. |
| A2 | Unevidenced observation: repeated OpenRouter calls reportedly changed routes for DeepSeek and Qwen with no cache read, retained a Modal route for Kimi with a 15,680-token cache read, and retained an AWS route for Claude with no cache read. No supporting artifact is checked in; routing and cache usage must be measured together before relying on this conclusion. |
| A3 | Source-audited limitation, without a checked-in telemetry capture: existing staging telemetry exposes cache reads by model, but not transport, reasoning-field bytes, compaction decisions, evicted-then-refetched results, or tools assigned versus called. It cannot currently supply C1's rollback signal. |
| A4 | First-party and route-published pricing was reconciled into the model catalog. Unpublished cache operations remain `None` internally and fail closed if usage reports them. The model-options API exposes only published numeric rates. |

## Design decisions

The D-series rows are accepted specifications. Rows explicitly marked as
implemented are covered by the branch; the remaining transport experiments
stay disabled when the pinned client cannot satisfy their evidence contract.

### D1: one pre-request compaction check

Every model request passes one check before it is opened
(`_ensure_provider_context_budget` in `framework/agents/agent.py`). It measures
what the request sends — system messages, history as the model receives it, tool
schemas — plus the reserved output, against `HISTORY_COMPACTION_THRESHOLD_PCT` of
the active model window. Over it, attachment bodies are deferred first, then
everything before the current user turn is compacted once
(`ConversationMemoryManager.compact_history`); a request that still does not fit
raises `OutboundContextBudgetExceeded` before dispatch. No other path compacts:
there is no turn-start or post-tool-batch trigger, no reactive retry after a
provider context-window error, and no provider-side `context_management`.

The compacted request is the system messages, one user-role handoff message and
the current turn verbatim. The handoff is written by the request's own model with
the conversation's stored system messages and tool schemas (`tool_choice="none"`)
in fixed sections (Goal, User instructions, Decisions, Work completed, Key facts
and identifiers, References, Errors and dead ends, Open items and next step,
Unverified). Code, not the model, carries the recent user messages verbatim and
the re-fetchable ids (tool-call, `art_`, `cr_` and attachment ids) beside it. The
summarizer input includes tool-call arguments.

Provider-native compaction is not used. OpenAI Responses compaction was verified
live earlier (an opaque item replayed after retaining only `type`, `id` and
`encrypted_content`; LiteLLM's output-only `created_by` field was rejected), but
storing and resending the item needs a model-catalog capability and a
conversation part for the item. Until both exist, the local handoff is the only
compaction. The local path retains B8's visible, conservative 16,000-token window
when model metadata is missing.

### D2: structural version semantics

`structural_version` changes only when canonical replay meaning or ordering
changes. Append-only inserts and a streamed response moving from `streaming`
to `completed` do not change it when content and ordering are otherwise the
same. Replacement, deletion, compaction, guardrail insertion, system-event
mutation, and memory projection changes do.

Snapshot readers validate the append cursor and structural version.
Writers update the known response row in place or append its final delta;
they do not invalidate the entire snapshot merely to record completion.
Before changing persistence, tests must cover concurrent tool output, a
worker restart between streaming and completion, replacement from sequence,
and out-of-order commits.

### D3: cross-turn cache-defeater program

The A1 seven-turn attributed run settles the premise. The trailing runtime
datetime is hoisted into `system[]` ahead of the message history and is the
measured first divergent block on 11 of 13 consecutive request pairs; it holds
cross-turn reads flat at the 10,325-token tools plus static-system prefix,
while the byte-frozen arm's reads climb to 11,597 over the same seven turns.
Relocating or coarsening that datetime is justified on evidence and A1 no
longer blocks it.

**The datetime defeater is fixed (persisted-derivation stamps).** The trailing
runtime datetime block is deleted outright -- there is no surviving fallback
branch. Time now rides a `<sent_at/>` anchor on every user-role message,
rendered at history-assembly time by one shared helper
(`history_rebuilder.stamp_user_message`) that the live append, the root
rebuilder, the scoped sub-agent rebuilder and the continuation-injection sites
all route through, so a given conversation part renders identical bytes on
every path and on every future rebuild. The anchor derives from the part's
immutable `conversation_parts.started_at`, never from a clock read at
assembly, which is what makes it byte-stable; runs with no part-backed trigger
resolve the instant once per run instead. The stamp is never persisted into
stored content, so the audit trail and the SPA's message bubbles still hold
the user's exact words, and existing conversations pick up anchors
retroactively. A static convention line in `50-execution_protocol` teaches the
model to interpret each anchor as its message's send time. Actual current time is read on demand with `get_current_time`, without changing the cached prefix.

The three-arm rerun measures the fix on the same model and settings: arm A
(pre-fix) stays flat, arm B (byte-frozen control) grows, and arm S (the new
production shape) tracks arm B rather than arm A. Reproduce with
[a1_history_cache_attribution.py](https://github.com/esconsulting-io/agentflow/blob/f5afb7dc39f3d87303e00677d286aefe35283feb/scripts/experiments/a1_history_cache_attribution.py) at commit `f5afb7dc39`; the per-request counters
it measured are recorded in
[a1-measured-arms-2026-08-23.json](https://github.com/esconsulting-io/agentflow/blob/f5afb7dc39f3d87303e00677d286aefe35283feb/scripts/experiments/fixtures/a1-measured-arms-2026-08-23.json) at the same commit.

**The wiki listing moved into the cached prefix.** `available_wiki` is catalog
state, not per-turn context: it changes only when the wiki changes, so it now
renders inside the cached system prefix instead of riding the trailing runtime
message. It renders in the per-user session region, not the tenant-static
segment, because the listing is owner-scoped: a per-user value placed before
the tenant breakpoint would make that segment differ for every user and cost
the tenant-level cache read for all of them, to buy nothing — the session
region is cached too. A wiki edit therefore re-caches only the tail of the
system message, and both static breakpoints survive it unchanged.

**The goal defeater is fixed (persisted transition events).** The trailing
message's `active_goal` block is deleted with it. It rebuilt the whole durable
goal state -- status, summary, criteria, journal, attention, active waits,
drift flags, and clock-relative timings -- on every goal-mode request, so the
hoisted `system[]` prefix changed whenever the goal moved. Goal state now
reaches the model as persisted `<goal_transition>` conversation events, written
by the goal service at the transition itself (`framework/goals/transition_events.py`),
which replay as ordinary dated user-role history and never change again. The
events are edge-triggered: a mutation whose rendered state is byte-identical to
the state before it persists nothing, so a no-op checkpoint or a journal
rewritten to the same text adds no history. Each event carries the full state
as of that moment, so the most recent one is the current state and the ones
before it are the goal's timeline -- strictly more than the snapshot block ever
showed. A static line in the goal-mode guidance teaches that convention.

Clock-relative fields the block carried (`elapsed_seconds`,
`seconds_until_deadline`, `seconds_since_last_goal_update`, and the per-wait
countdowns) do not survive as events and were not reintroduced anywhere: an
event is a fixed instant. The events print absolute timestamps instead, and the
model derives elapsed time from the `<sent_at/>` anchors, which now also stamp
system-event parts.

**The goal-mode guidance moved into the session system prefix.** Persisting the
transition events left one residual divergence, and it was the shared reminder
mechanism rather than goal state: the static `goal_mode` guidance (~5.2 KB) was
appended to the live user turn inside `<system_reminders>`, and reminders are
not persisted into replay input, so the next rebuild of that same turn dropped
the guidance and rewrote bytes the previous request had already sent. It cost
one turn of cached history per goal-mode turn instead of the whole prefix.

The guidance is now a runtime prompt block, which places it in the
per-conversation session region of the system prefix -- after both static cache
breakpoints, alongside `<current_user>` and user memory. The agent-static and
tenant-static segments are byte-identical whether or not a goal is running, so
no cached segment depends on goal state. The guidance itself is a pure function
of the goal's autonomy: nothing per-request is interpolated, no goal id,
objective, status, version or criterion reaches it. It is therefore edge-
triggered like everything else in this program -- the prefix changes once when
the goal starts and once when it ends, and every request in between reads it.

Sub-agents keep the guidance. It is written after root chat preparation records
its prepared-block ledger, so `for_child_agent` does not strip it, and the
session region renders for delegated invocations too. It stays part of the
leading system message, so the Anthropic ordered-system-message validator --
which rejects only a system/developer message after the first user turn -- is
untouched.

There is no periodic goal re-anchor: goal state reaches the model only through persisted `goal_transition`
events.

Offline attribution, `tests/component/context/test_prefix_stability_matrix.py` scenario 5:
consecutive goal-mode requests are assembled through the real rebuild and
injector, transformed by LiteLLM's real Anthropic transform, and digested with
the shared `tests/utils/cache_attribution.py` helpers. At the pre-fix shape the first divergence lands
at `system[1]` on every consecutive pair; with the events persisted it moved to
`messages[...]` at the previous request's own last block; with the guidance
hoisted it is strictly `appended` -- the first divergence index is exactly
`len(previous)`, so every byte the previous request sent is still a readable
cached prefix.

With every rider relocated, the trailing request-scoped runtime message has no
content left to carry in any operation, and the code that built it -- along with
the second, always-empty key tuple that fed it -- is deleted rather than left
dormant.

Other system blocks require a provider-adapter contract: preserve authored
order, identify whether the transport hoists the block, and place a cache
breakpoint only on content that remains at that position on the wire. A block
that the adapter cannot represent in order must surface an unsupported
contract; it must not be silently hoisted. Reasoning/thinking blocks count in
the provider's real cache lookback. Memory refresh is a deliberate suffix
change and must be measured as such.

### D4: keep decay and eviction separate

Do not unify them. Enrichment decay owns rendered user-context provenance and
names a domain-specific re-fetch path. Hydration eviction owns tool results
and preserves tool/cache/artifact handles. Their triggers may both use user
turn age, but merging the passes would erase distinct contracts and create a
normalization layer. The decay stub is now a fixed point; further tuning is
blocked on A3 telemetry and task-quality evaluation.

### D5: reasoning replay contract

The internal contract is keyed by provider, model, and transport and declares
representation, replay scope, whether replay is mandatory in tool loops, and
model-switch behavior. Signed or opaque reasoning is replayed only for the
exact provider, model, and transport that produced it. Cross-provider and
cross-model replay is denied by default.
Responses requests replay every stored turn's response items. Anthropic and OpenRouter adapters preserve their
provider-native signed representation or reject the route.

### D6: summarizer window sizing

The summarizer receives a payload that is preflighted against the summarizer
model's own window, including prompt and output reserve. Oversized history is
chunked deterministically on complete conversation turns, summarized, then
reduced once. If the irreducible prompt or one atomic turn cannot fit, surface
a terminal sizing error. Do not truncate silently or switch to an unapproved
fallback model.

### D7: checkpoint compatibility

A checkpoint fingerprint includes the summary model, prompt version,
compaction adapter and mode, retention policy, and schema version. A missing
field is incompatible. Compatibility is checked before reuse and before CAS
write so a concurrent policy change cannot publish a stale checkpoint.

### D8: remove `max_conversation_messages` in two phases

Phase A replaces the count trigger with the accepted transport-specific
window trigger while keeping the persisted field readable. Phase B deletes
the field only after repository and extension consumers, generated schemas,
API clients, fixtures, and stored agent definitions have been enumerated and
migrated. This is a separate migration PR with rollback instructions.

The repository enumeration found the Phase B contract is AgentFlow-internal;
the removal is prepared as that separate PR. The downgrade refuses to invent
replacement values for data deleted by the upgrade; rollback requires restoring
a database backup.

### D9: telemetry governance

Before A3 instrumentation, approve a low-cardinality allowlist: environment,
provider, canonical model, transport, decision, and outcome. Record numeric
token/byte/count/latency values only. Never emit prompt text, reasoning,
tool arguments/results, cache identifiers, conversation identifiers, tenant
identifiers, or user identifiers. Define sink, retention, sampling, access,
and deletion policy before collection.

The implemented C1 rollback counters use the existing DogStatsD sink at 100%
sampling, with `include_tenant=False`. Their only tags are the allowlisted
`decision` and `outcome`; the payload histogram is numeric bytes. Metrics are
emitted only when DogStatsD is configured. Enabling them in an environment is
conditional on that environment's existing Datadog retention, access, and
deletion policy; this change neither creates a new store nor changes those
controls.

## Experiment outcomes

### C1: hydration eviction

The branch changes the policy to 5,000 characters after three real user turns and
adds request-scoped eviction/refetch outcomes. In a four-case live Anthropic
trial spanning payload size and user-turn age, the previous 1,000/1 policy
refetched 4/4 results; the candidate policy refetched 1/4. Both answered 4/4
facts correctly after any required hydration. This is useful pre-rollout
evidence, not a substitute for the governed production rollback signal.

### C2: reasoning display

The persisted `showReasoning` preference governs Anthropic's provider-side
thinking display just as it governs the OpenAI timeline (the existing default
preference remains enabled). For direct Anthropic models, the runtime preserves the selected `reasoning_effort` and sends
`thinking.display="summarized"` when the preference is enabled, or
`"omitted"` when it is disabled. This controls visibility and streaming
latency only; it does not enable thinking or change the model's reasoning
effort. The preference is applied at the authenticated execution boundary, and
the existing timeline filters the resulting reasoning events consistently with
OpenAI.

### C3: clear old thinking

Do not enable `clear_thinking_20251015` on the pinned streaming path. A live
three-turn Anthropic request applied the edit, cleared two thinking turns, and
retained the correct answer. The raw `message_delta` carried
`context_management.applied_edits`, but LiteLLM 1.84.10 dropped it from the
normalized stream. A non-streaming call exposes it only through hidden provider
fields. Until the primary stream preserves `applied_edits`, AgentFlow cannot
evaluate the rollback criterion and the independently reversible trial remains
off.

## Intentionally disabled work

- C1 is implemented with its governed rollback counter; rollout still requires
  environment policy confirmation and production task-quality observation.
- C2's summarized display is now preference-controlled per the persisted
  `showReasoning` setting; the earlier TTFT observation remains a documented
  visibility/latency tradeoff, while the provider-generated summary avoids
  exposing raw hidden reasoning.
- C3 remains off because the pinned streaming client drops `applied_edits`.
- Tool search/deferred loading remains an integration spike. The pinned
  transport currently normalizes provider tool calls into shapes that the
  local executor may interpret as unknown tools.
- Snapshot-integrity changes follow D2; the `CachedResultTooLarge` recovery
  path follows evidence that the failure occurs in production.

## Sources

- [Anthropic compaction](https://platform.claude.com/docs/en/build-with-claude/compaction)
- [Anthropic extended thinking display](https://platform.claude.com/docs/en/build-with-claude/thinking)
- [OpenAI Responses compaction](https://developers.openai.com/api/reference/java/resources/responses/methods/compact)
- [OpenAI model and reasoning guidance](https://developers.openai.com/api/docs/guides/latest-model)
- [OpenRouter prompt caching](https://openrouter.ai/docs/guides/best-practices/prompt-caching)
- [OpenAI pricing](https://platform.openai.com/pricing)
- [Anthropic pricing](https://platform.claude.com/docs/en/about-claude/pricing)
- [Google Gemini pricing](https://ai.google.dev/gemini-api/docs/pricing)
- [DeepSeek pricing](https://api-docs.deepseek.com/quick_start/pricing/)
- [OpenRouter model catalog](https://openrouter.ai/api/v1/models)

### Authorized resource changes after a prompt freezes

The frozen system bytes remain unchanged. Newly frozen prompts record content-free catalog baseline hashes in
reserved `resource_catalog:*` runtime components of the existing provenance receipt, including empty catalogs.
This keeps the receipt JSON shape readable by existing consumers. Only selected, system-placed, Core-managed
skill, artifact and KB catalog blocks qualify; custom bodies, base/extension replacements, disabled blocks and
user placement retain their existing contracts. Older receipts without these explicit baselines remain unknown.

Each later run compares fresh authorized catalog material against those exact receipt-attested frozen catalog
bytes. Skills and artifacts reuse the bound resource graph. KB metadata uses one authorized bulk read when its
scope is nonempty; no per-resource lookup or embedding call is added, and the existing prompt SQL budget applies.
Only changed/new entries and withdrawn identities enter the current turn's reminders. Withdrawals precede large
additions. Each update is escaped data bounded to 4,096 characters; incomplete previews explicitly mark omitted
changes unknown. Runtime tool authorization remains authoritative. A refresh failure reports unknown availability
instead of silently treating the catalog as empty.

These are ephemeral reminders, following the existing replay contract; this does not rewrite stored prompts,
prior trace bytes or historical turn inputs. A child removes its parent's updates and derives its own under its
own assignment and scope. Catalog changes do not enable a disabled/custom teaching block or widen a caller's
resource ceiling. This is local source/fixture qualification, not hosted inventory or deployment evidence.

### Correcting or forgetting an already frozen core memory

Migration `0405_core_memory_withdrawals` adds content-free namespace counters. An UPDATE or DELETE of an existing
core fact increments its old owner/partition/user-or-agent namespace in the same transaction. Core-to-archival
moves and scope changes withdraw from the old namespace; inserts and unrelated additions preserve frozen bytes.
No-op metadata updates leave counters unchanged. A rollback also rolls back the counter.

Chat preparation captures applicable revisions before rendering, with one bounded bulk query for at most the user
and agent namespaces. Stored scope keys and existing memory-access provenance bind that captured revision. Children
capture their own namespace; bare wakes reject stale prompts. Queued payloads never supply this DB-owned revision.
After a correction or forget, a later chat or wake renders current core memory instead of resending the stale frozen
fact. Historical frozen prompts, exact use links and traces remain retained; this is future prompt invalidation,
not retrospective erasure of transcripts or a rewrite of explicit authoring/replay inputs. Already running turns
keep their admitted snapshot. New deployments rebuild legacy prompt scopes on next use.

Apply 0405 before deploying readers. Legacy writers are covered by the DB trigger; legacy readers still reuse old
scopes, so drain those readers before relying on this behavior. Populated downgrade refuses to discard withdrawal
evidence. Rollback requires a reviewed forward-compatible reader, not dropping the counters. This receipt covers
local disposable PostgreSQL and scripted model requests, not hosted adoption.

### Explicit Prompt Builder edits replace the authoritative prompt

Selected system definitions now have a content-free configuration hash captured from the same authorized bulk
metadata snapshot used to render them. The hash includes ordered selected bodies and placement/ownership, not
changing catalog contents, memory additions, description text or builder output. An explicit body edit, selection
change or removal gets a fresh full system prompt; the old prompt remains stored for historical use links and
explicit replay. A large edited block uses the existing full-prompt validation and context fitting. It is never
truncated into an overlay above contradictory removed instructions.

Root chat adds no metadata reads. Delegated agents derive their own hash from their scoped rows. Bare wakes read
current effective configurations and authorized prompt rows once, before deciding whether the latest stored prompt
still applies; a mismatch renders current definitions using the existing unattended-run semantics. Queued input
cannot supply the captured hash. Legacy receipts without this attestation refresh on next use. Changes to runtime
company/profile data and arbitrary dynamic builder output are separate from explicit Prompt Builder edits and do
not claim a live configuration refresh through this mechanism.

Prompt publication validates the complete prospective catalog before saving definitions or the selection. A newly
created static block placed after a dynamic lane is refused before any row changes; corrected placement can retry
with the same expected revision. This shares the existing preview row projection and canonical slot rules.

Bootstrap snapshot convergence selects this release's known system agents and active tenant-created agents before
acquiring locks. Preserved system agents from other releases/extensions remain untouched and cannot block this
release's convergence merely by holding their row or agent advisory lock. Supported publication locks for selected
agents are retained. This narrows lock ownership; it does not eliminate contention among agents being converged.
