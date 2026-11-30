# Context-window fitting

`ConversationMemoryManager._manage_history_core` owns tail fitting and summarization. Its callers retain distinct,
intentional modes:

| Entry point | Eviction | Checkpoint behavior |
| --- | --- | --- |
| Turn start | Replay durable tool-result evictions, then normal eviction | Reuse or update root/stable delegated scope |
| Completed tool turn | Normal eviction before history management | Same root/stable delegated scope |
| Assembled outbound request | Forced eviction when the complete input plus output reserve exceeds policy | Force a synchronous checkpoint update, then rebuild |
| Provider context-window rejection | Aggressive recent-tail recovery | No checkpoint writes; one recovery attempt |

Provider requests carry the locally assembled transcript; remote Responses chaining is retired. Pre-request
compaction rebuilds that transcript from the durable handoff, including eligible local reasoning artifacts.

`framework/agents/context_window.py::fit_attachment_context` is the common copy-on-write attachment pass. Turn start
uses the per-message history budget so an oversized recent attachment cannot fail history fitting before outbound
preparation. The outbound guard measures the complete assembled request, including system instructions, tools, and
output reserve. Each pass defers latest user attachment bodies, retaining the UUID/title manifest and `read_attachment`
instruction; tool and assistant content are untouched. If checkpoint compaction rebuilds the request from history,
attachment fitting runs again because rebuilding can restore an inline body. Cached transcript messages remain intact.

The regression in `test_agent_chat_context_budget.py::test_context_guard_compacts_through_the_checkpointed_path` uses real
token counts and checkpointed memory management, with and without a restored attachment. Removing the second attachment
pass must fail the mixed case while leaving the attachment-free case working.

Internal seq and citation-source bookkeeping use the shared `HISTORY_BOOKKEEPING_KEYS` contract. Direct LLM service
dispatch applies `MESSAGE_PROVENANCE_KEYS`, which additionally removes durable citation authority/format metadata if a
caller supplies it. Agent history/checkpoint comparisons retain their existing two-key exclusion. Provider-specific
reasoning replay retains its separate validation. This boundary introduces no transcript schema or persisted-history change.

These are policy entry points, not four independent fitting engines. They reuse the memory manager and final
assembled-request guard. In particular, provider-rejection recovery must not advance a durable checkpoint over input
that the provider rejected.
Combining those modes must preserve those boundaries rather than applying one unconditional checkpoint operation.
