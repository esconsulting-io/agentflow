# Context ledger decisions

This document records the outcomes of the context-management audit against
AgentFlow `36017ed7a`. It separates verified fixes from experiments that still
need production evidence. It is not a rollout plan and does not authorize a
deployment.

## Verification outcomes

| Item | Outcome |
|---|---|
| A1 | A two-turn AgentFlow request reused 5,039 Anthropic cache tokens while the trailing runtime datetime changed. This verifies static-prefix reuse only: prior-turn cache anchors are not eligible until four user turns have completed. The datetime prediction remains unevidenced pending an attributed run of at least five turns. A separate mutation reportedly produced `system_changed`, but its diagnostic artifact is not checked in. |
| A2 | Unevidenced observation: repeated OpenRouter calls reportedly changed routes for DeepSeek and Qwen with no cache read, retained a Modal route for Kimi with a 15,680-token cache read, and retained an AWS route for Claude with no cache read. No supporting artifact is checked in; routing and cache usage must be measured together before relying on this conclusion. |
| A3 | Source-audited limitation, without a checked-in telemetry capture: existing `dev-next` telemetry exposes cache reads by model, but not transport, reasoning-field bytes, compaction decisions, evicted-then-refetched results, or tools assigned versus called. It cannot currently supply C1's rollback signal. |
| A4 | First-party and route-published pricing was reconciled into the model catalog. Unpublished cache operations remain `None` internally and fail closed if usage reports them. The model-options API exposes only published numeric rates. |

## Design decisions

The D-series rows are accepted specifications. Rows explicitly marked as
implemented are covered by the branch; the remaining transport experiments
stay disabled when the pinned client cannot satisfy their evidence contract.

### D1: split compaction by transport

Compaction is a transport capability, not one shared history transform.

| Transport | Contract |
|---|---|
| Stateless chat completions | Measure the complete projected request and use local checkpoint compaction. Success requires the projected request, including system instructions, tools, retained tail, and output reserve, to fit the active model window. |
| Anthropic Messages with native compaction support | Prefer `compact_20260112`. Persist and replay the returned compaction block exactly. Do not retry the same turn through local compaction after a native block may have been produced. |
| OpenAI Responses with native compaction support | Use the Responses compaction contract and treat returned compaction items as opaque continuation state. Do not parse or translate them into a local summary. |
| Chained Responses without an enabled native compaction path | Local history compaction is not a valid success: `previous_response_id` still retains provider-side state. Stop before dispatch with an explicit unsupported-state error until a measured chain-break/rebase operation exists. |

Every adapter must define: capability detection by exact provider and model,
the measured input, response-token reserve, retry limit, persisted checkpoint
shape, terminal error, and billing attribution. Unsupported native compaction
capabilities fail closed. The existing local path retains B8's visible,
conservative 16,000-token window when model metadata is missing; a new native
adapter requires exact window metadata. A provider switch starts a new chain;
it never carries opaque native compaction state across providers.

Anthropic documents server-side compaction as its recommended strategy for
long-running conversations. A live pinned-client comparison produced native
Anthropic compaction blocks, but the primary streaming adapter does not yet
persist them. OpenAI Responses compaction was verified live: an automatic
compaction request returned an opaque item, replay succeeded after retaining
only `type`, `id`, and `encrypted_content`, and LiteLLM's output-only
`created_by` field was rejected when replayed. This branch enables automatic
OpenAI Responses compaction with an exact registered-window threshold and
records only whether a compaction item was applied; normal continuation stays
in the provider-owned chain, while a stale chain rebuilds from canonical
history. It does not retain an otherwise-unused encrypted blob. Anthropic
native compaction remains disabled until streaming persistence is complete.
Chained xAI therefore measures the full canonical projection and fails closed
at the policy threshold; a small request delta cannot establish the occupancy
of provider-owned state. Stateless routes reserve the request's explicit
output limit, or the existing conservative default when no limit is supplied.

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

The two-turn A1 result does not exercise prior-turn cache anchors, so it does
not resolve whether trailing runtime datetime defeats cross-turn reuse. Keep
that question open until an attributed run reaches at least five user turns;
no relocation or persistence change is justified before that evidence exists.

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
OpenAI chained Responses relies on provider state; stateless Responses replays
all required response items. Anthropic and OpenRouter adapters preserve their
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
the removal is prepared as that separate PR. Its downgrade restores the column
with the historical default but cannot recover per-agent values deleted by the
upgrade, so rollback requires a database backup if those values must be
preserved.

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

Do not enable `thinking.display` by default. Three live Opus 4.8 calls per arm
showed median first-text latency increasing from 1.468 seconds (`omitted`) to
2.966 seconds (`summarized`), while the summarized arm exposed 57-105
reasoning characters per response. `showReasoning` is currently a presentation
preference, not authorization to collect and persist new provider-generated
reasoning. The TTFT rollback criterion fired and the governance contract is
unsettled, so no request-path change is justified.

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
- C2 remains off because both the TTFT rollback trigger and the data-governance
  ambiguity were observed.
- C3 remains off because the pinned streaming client drops `applied_edits`.
- Tool search/deferred loading remains an integration spike. The pinned
  transport currently normalizes provider tool calls into shapes that the
  local executor may interpret as unknown tools.
- Snapshot-integrity changes follow D2; the `CachedResultTooLarge` recovery
  path follows evidence that the failure occurs in production.

## Sources

- [Anthropic compaction](https://platform.claude.com/docs/en/build-with-claude/compaction)
- [OpenAI Responses compaction](https://developers.openai.com/api/reference/java/resources/responses/methods/compact)
- [OpenAI model and reasoning guidance](https://developers.openai.com/api/docs/guides/latest-model)
- [OpenRouter prompt caching](https://openrouter.ai/docs/guides/best-practices/prompt-caching)
- [OpenAI pricing](https://platform.openai.com/pricing)
- [Anthropic pricing](https://platform.claude.com/docs/en/about-claude/pricing)
- [Google Gemini pricing](https://ai.google.dev/gemini-api/docs/pricing)
- [DeepSeek pricing](https://api-docs.deepseek.com/quick_start/pricing/)
- [OpenRouter model catalog](https://openrouter.ai/api/v1/models)
