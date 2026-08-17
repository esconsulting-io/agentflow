# Context surfaces

AgentFlow has five model-visible context surfaces. The surface name answers
where the content belongs; its lifetime answers whether the next request may
reuse it. Keep these rules explicit instead of inferring them from an XML tag
or from where a string happened to be rendered.

## Contract

| Surface | Owner and producer | Model placement | Lifetime | Persistence | Trust boundary | Primary consumers |
| --- | --- | --- | --- | --- | --- | --- |
| Prompt Blocks | Prompt Block registry, configuration, and prompt builder | System message or user content, according to the block's message/lane metadata | Conversation or turn, as declared by the block | Follow the existing Prompt Block scope | Configured or server-owned prompt material | Prompt builder, runtime prompt groups, history replay, context-usage diagnostics |
| `request_context` | Request preparation and `RuntimeContext`, wrapped by `wrap_request_context` | A temporary trailing system message after conversation history | One model request | Never persisted as conversation input | Server-assembled request state; validated at the request boundary | Prompt mixin, direct and child-agent preparation, model request |
| `turn_context` | Runtime context and turn-specific enrichment, wrapped by `wrap_turn_context` | Attached to the active user turn | One user turn | Only through the existing explicit replay subset, currently page and selection context with bounded history decay | Server-assembled context selected for this turn | Prompt mixin, history rebuilder, model request, context-usage diagnostics |
| `system_reminders` | Memory, goal, loading-warning, and other bounded reminder producers, wrapped by `wrap_system_reminders` | Appended to the active user turn after turn context | Current user turn | Not replayed by default; regenerated from current state | Framework-owned directive or notice, not durable user history | Prompt mixin, model request, context-usage diagnostics |
| `system_events` | The registered system-event service and its producers | Durable event content in conversation history and timeline projections | Conversation history | Persisted according to the registry's history and timeline visibility rules | Server-authored structured event with validated metadata and internal actions | History rebuild, timeline APIs, Agent Lab, SPA event presentation |

These surfaces are therefore not interchangeable:

- Use a Prompt Block for reusable configured prompt material.
- Use `request_context` for information needed to assemble this request but
  not needed by a future history rebuild.
- Use `turn_context` for information attached to this user turn. Persist it
  only when the existing replay path explicitly opts in.
- Use `system_reminders` for bounded current-turn notices or directives. If a
  reminder should appear again, its producer must evaluate current state and
  generate it again.
- Use `system_events` for durable facts or lifecycle records that belong in
  conversation history or the timeline.

## Message shape

The normal model request follows this shape:

```text
system: configured system Prompt Blocks
conversation history, including durable <system_events>...</system_events>
user:   current user message
        <turn_context>...</turn_context>
        <system_reminders>...</system_reminders>
system: <request_context>...</request_context>
```

`request_context` is appended after the active user turn as a temporary system
message. `turn_context` and `system_reminders` stay attached to the active user
message. Durable system events are rebuilt from stored conversation parts
according to their registered visibility; they are not a substitute for a
current-turn reminder.

## Ownership and validation

- Prompt Block scope and lane metadata remain the source of truth for reusable
  prompt material. Do not add a second persistence rule in a consumer.
- `framework/prompts/system_context.py` owns the canonical wrappers. New writes
  use `turn_context`; context-usage reads retain the old `system_context` tag
  as a turn-context alias for persisted history.
- `request_context`, `system_reminders`, and `system_events` are reserved
  Prompt Block names because their envelopes are classified by tag.
- `app/endpoints/chat_preparation.py` owns the hidden persisted-turn boundary.
  It persists only the explicit replay-safe turn-context subset and drops the
  reminder lane.
- `framework/services/system_events.py` owns registered event names,
  visibility, timeline position, and allowed internal actions. Producers use
  that registry rather than constructing durable event metadata independently.
- `framework/context_usage.py` attributes each canonical wrapper directly to
  its category. Other tags remain Prompt Blocks because arbitrary tags are a
  valid part of configured Prompt Block content; adding a new runtime surface
  requires updating the classifier and its tests.

## Deliberately deferred

This contract does not introduce a generalized context manifest, a shared
token-budget scheduler, per-item retention or redaction metadata, database
migrations, or a typed event-payload/generator framework. Those are follow-up
decisions to make only if the explicit existing boundaries stop being
understandable or verifiable.
