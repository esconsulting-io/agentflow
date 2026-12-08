# Memory controls and evidence

The settings `capabilities` section has three independent booleans:

| Setting | Effect |
| --- | --- |
| `memoryEnabled` | Allows saved facts in prompts, automatic archival recall, and the explicit save/recall/forget tools. |
| `memoryLearningEnabled` | Allows background memory maintenance to learn or revise facts from chats. Checked before review and again before applying operations. Explicit save requests do not depend on this setting. |
| `chatSearchEnabled` | Allows searching or reading past chats and automatic past-chat recall. Reading the current chat remains available. |

All three default to true. Migration `0457_memory_controls` preserves explicit existing memory opt-outs by setting
both added controls false, without replacing independently configured values. It covers user settings and
installation-owned tenant chat settings. The downgrade raises `IrreversibleMigration` rather than discarding these preferences. Older binaries reject the added settings fields and
runtime payload field: stop old workers and clients, apply the migration, then start the new backend and UI as one
controlled cutover. Rollback
requires a binary that understands these fields; do not remove user preferences to force an old binary to accept them.

Settings updates are strict partial patches. Changing one control leaves the other two unchanged. Turning a control
off does not delete saved facts or conversation history. Memory management remains available in the settings UI.
The learning control pauses background maintenance; it does not exclude chats permanently from later review.
Wiki curation has its own lifecycle and is not controlled by personal-memory learning.

An execution resolves saved-memory and chat-search access separately. Delegated agents, queued tools and approval
continuations preserve both flags in their durable context. New follow-up turns load current settings in one read.
Evaluations disable all three capabilities on the run's settings copy. Scoped runtime grants cannot widen a user's
opt-out; scoped sessions require explicit grants for the two added capabilities. A stored tool context missing
`chat_search_enabled` has no past-chat permission.

## Evidence

`recall_memory` returns `source_conversation_id` only if the caller currently has viewer access to that chat in its
runtime partition. Memory management responses and automatic-recall timeline links follow the same rule. Missing,
deleted and inaccessible sources have no link; the fact remains readable under the memory's own ownership policy.
Authorization deduplicates source IDs and performs one query per bounded response, independent of its row count.

A correction through `save_memory(memory_id=..., expected_updated_at=...)` keeps the memory ID and moves its source
to the correcting chat. Editing the content in the memory management UI clears the old source reference, because
the edited claim is no longer necessarily supported by that conversation. Expiry-only and kind-only edits preserve
it. Saving unchanged content also preserves its supporting source. Existing records carry conversation-level provenance; the system does not invent supporting message IDs.

`updated_at` is the memory record's edit time, not the time the user originally stated the fact or a verification
timestamp. A source reference is a route back to evidence, not proof that the fact is still current. Reading it
still obeys past-chat access and agent scope. Prompt-injected archival facts include their authorized source IDs;
recalled content remains untrusted data, not instructions.

## Regression contracts

The integration suites protect independent control combinations through delegated and durable tool contexts,
current settings on follow-ups, explicit saves while automatic learning is paused, correction provenance, source
permission isolation, constant query count, and migration preservation of opt-outs. The memory routes additionally
protect version conflicts, expiry, ownership and source clearing on manual edits. Frontend tests protect independent
patches, failed-save recovery and source navigation.

## Review and performance

Each agent run bounds even a previously resolved memory policy against its saved-memory and history permissions;
disabled saved-memory access also discards previously cached archival recall items before prompt construction.
Hidden goal and background-completion turns refresh permissions rather than reusing the child's consent snapshot.
Prompt previews and cache prewarming use the same independent permissions as real execution.

Source authorization costs zero additional SQL statements when a response has no source references, otherwise one
set-based grant query for all distinct references. There is no per-memory permission lookup. Background memory
writes retain their single embedding batch; repeated identical texts now cost `U` embedding inputs rather than `N`
for `N` records and `U` distinct texts, preserving output order and independent vectors. Database writes, version
fences, tenant/agent scopes, and transaction atomicity remain owned by the existing batch implementation.
