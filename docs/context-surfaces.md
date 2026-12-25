# Context surfaces

AgentFlow has four model-visible context surfaces. The surface name answers
where the content belongs; its lifetime answers whether the next request may
reuse it. Keep these rules explicit instead of inferring them from an XML tag
or from where a string happened to be rendered.

## Frozen system prompt

The first request for an agent, participant, request selection and personal memory scope stores its rendered system message. Later requests in that scope reuse the same bytes. A change to the personal partition or either core-memory permission selects a different stored prompt. A background wake can reuse the latest root prompt only when its receipt confirms the same memory access. Older prompts remain available to historical traces. On first use after upgrade, the new scope renders once.

Changes to the agent’s voice, style or verbosity appear in a current-turn reminder when they differ from the frozen defaults. Per-call preference overrides keep precedence. Authorized resource catalogs and managed company facts also refresh through bounded reminders. Explicit prompt-definition edits and core-memory corrections/withdrawals select a new attested scope; old prompt receipts remain intact. Tool authorization continues to use the current access policy.

## Contract

| Surface | Owner and producer | Model placement | Lifetime | Persistence | Trust boundary | Primary consumers |
| --- | --- | --- | --- | --- | --- | --- |
| Prompt Blocks | Prompt Block registry, configuration, and prompt builder | System message or user content, according to the block's message/lane metadata | Conversation or turn, as declared by the block | Follow the existing Prompt Block scope | Configured or server-owned prompt material | Prompt builder, runtime prompt groups, history replay, context-usage diagnostics |
| `turn_context` | Runtime context and turn-specific enrichment, wrapped by `wrap_turn_context` | Attached to the active user turn | One user turn | Only through the existing explicit replay subset, currently page and selection context with bounded history decay | Server-assembled context selected for this turn | Prompt mixin, history rebuilder, model request, context-usage diagnostics |
| `system_reminders` | Memory, goal, loading-warning, and other bounded reminder producers, wrapped by `wrap_system_reminders` | Appended to the active user turn after turn context | Current user turn | Not replayed by default; regenerated from current state | Framework-owned directive or notice, not durable user history | Prompt mixin, model request, context-usage diagnostics |
| `system_events` | The registered system-event service and its producers | Durable event content in conversation history and timeline projections | Conversation history | Persisted according to the registry's history and timeline visibility rules | Server-authored structured event with validated metadata and internal actions | History rebuild, timeline APIs, Agent Lab, SPA event presentation |

These surfaces are therefore not interchangeable:

- Use a Prompt Block for reusable configured prompt material.
- Use `turn_context` for information attached to this user turn. Persist it
  only when the existing replay path explicitly opts in.
- Use `system_reminders` for bounded current-turn notices or directives. If a
  reminder should appear again, its producer must evaluate current state and
  generate it again.
- Use `system_events` for durable facts or lifecycle records that belong in
  conversation history or the timeline.

## Conversation system prompt lifetime

The first successful system render is stored for each conversation, agent, user and explicit request resource
scope. Later turns in that scope reuse the stored bytes. Explicit Prompt Builder definition changes select a
new scope rather than rewriting history. Resource assignments, response preferences and company facts use
current-turn reminders, so existing conversations adopt those changes without replacing their cached prefix.
Tool and resource authorization is still checked at execution time; a stored catalog never grants access.
Transient first-render failures fail the request rather than storing an incomplete prefix.

The framework-owned, selected system `company_context` block records an explicit digest even when empty.
Each run reads its current company name, website and overview in one joined tenant query, applies the
canonical authenticated branding decision, and emits a replacement reminder when needed. Scoped overrides
remain authoritative; a scoped remove resets to the tenant baseline. A missing field withdraws its old value.
An empty current profile explicitly clears prior live company updates, including when the original prefix
was empty. An unavailable live read marks the earlier facts unverified rather than silently reusing them.
The reminder is capped at 4096 characters, escapes context envelopes, and treats an omitted/truncated value
as unknown. It is fixed for all model rounds in that run and regenerated on the next chat or unattended wake;
it is not added to persisted user history. First-render prefix construction retains its existing cache.

Only selected Core-managed system company blocks participate. Custom bodies, disabled/user-placed blocks,
base/extension replacements and unattested historical bytes do not grant the framework permission to
replace those facts. A protocol marker in the prompt-configuration digest selects a new attested prefix once
for eligible pre-protocol conversations, preserving the old records. No migration or historical rewrite occurs.

Regression coverage: `test_persisted_company_edits_and_clear_reach_chat_and_wake_without_rewriting_history`
uses real profile writers, PostgreSQL chat/delegation and a wake, and checks both populated and empty starting
prefixes, bounded escaped replacement/clear reminders, stable historical bytes, and one live query per run.
`test_company_refresh_uses_winning_authenticated_scope_snapshot_not_cached_sibling_or_legacy_config`
protects the canonical authenticated policy projection; it starts after credential verification, not at JWT issuance.

## Message shape

The normal model request follows this shape:

```text
system: stored base prompt and invocation overlay, including direct-only <current_user>
        when present, and the agent’s <response_preferences>
conversation history, including durable <system_events>...</system_events>
user:   current user message
        <turn_context>...</turn_context>
        <system_reminders>...</system_reminders>
        <sent_at/>
```

`turn_context`, `system_reminders`, and the `<sent_at/>` anchor stay attached
to the active user message; nothing is appended after it. A temporary trailing
`<request_context>` system message used to carry per-request state, but the
provider hoists system messages into the cached prefix, so anything placed
there invalidated the prefix on every request. The name stays reserved below so
a Prompt Block cannot reintroduce the envelope. Durable system events are rebuilt from stored conversation parts
according to their registered visibility; they are not a substitute for a
current-turn reminder.

## Ownership and validation

- Prompt Block scope and lane metadata remain the source of truth for reusable
  prompt material. Do not add a second persistence rule in a consumer.
- `agentflow_core/context/system_context.py` owns the canonical wrappers. New writes
  use `turn_context`; context-usage reads retain the old `system_context` tag
  as a turn-context alias for persisted history.
- `request_context`, `system_reminders`, and `system_events` are reserved
  Prompt Block names because their envelopes are classified by tag.
- `agentflow_core/app/endpoints/chat_preparation.py` owns the hidden persisted-turn boundary.
  It persists only the explicit replay-safe turn-context subset and drops the
  reminder lane.
- `agentflow_core/conversations/system_events.py` owns registered event names,
  visibility, timeline position, and allowed internal actions. Producers use
  that registry rather than constructing durable event metadata independently.
- `agentflow_core/context_usage.py` attributes each canonical wrapper directly to
  its category. Other tags remain Prompt Blocks because arbitrary tags are a
  valid part of configured Prompt Block content; adding a new runtime surface
  requires updating the classifier and its tests.

## Deliberately deferred

This contract does not introduce a generalized context manifest, a shared
token-budget scheduler, per-item retention or redaction metadata, database
migrations, or a typed event-payload/generator framework. Those are follow-up
decisions to make only if the explicit existing boundaries stop being
understandable or verifiable.
