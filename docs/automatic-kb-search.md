# Agent-owned knowledge search preferences

`retrieval_mode` is the single control for when an agent searches its knowledge bases:

- `both`: automatic context retrieval and callable KB tools.
- `automatic`: automatic context retrieval, with callable KB tools hidden.
- `tool_calls`: callable KB tools, with automatic search and query rewriting skipped (the new-agent default).

New agents use `tool_calls`; every saved mode and explicit per-run choice remains authoritative. No second
enablement flag is added. Tool-only delegation resolves the child’s authorized KB metadata without initializing
unused search runtimes. New draft previews use this default; when an edit preview omits the mode, it retains the
saved agent’s mode. SPA creation initializes and resets to Tools only, while existing-agent editor fallbacks and
SDK omission behavior are unchanged.

## Packing automatic results

Chat, prompt preview and delegated agents use the same ranked hits. They admit complete source chunks across all knowledge bases, including the source and citation markup, up to 16,384 local KB tokens or one quarter of the selected model window, whichever is smaller. Before model selection the 16,384-token limit applies. A hit that cannot fit yields its place to the next ranked hit that can. The turn records the total and included counts.

## Saved search preferences

`kb_retrieval_options` persists strict agent defaults for result count, neighboring chunks, query rewriting,
expansion query count, and semantic/hybrid/keyword search. Per-run retrieval overrides remain authoritative,
including false and zero values where those values have a defined meaning. Query count includes the primary
expansion query; rewriting may additionally retain the original wording as a fallback.

Search preferences remain saved while the agent uses tool-call-only retrieval. Changing preferences does not
replace KB assignments or change `retrieval_mode`. Draft main-agent and sub-agent prompt previews use the staged
mode, memory policy, resource assignments, and search preferences without changing the saved agent.

Automatic recall resolves the executing agent's assigned readable KBs for context enrichment. It does not turn
root-agent assignments into an inherited run allowlist. Children retain their own assigned KBs when the caller
omits a KB selection. Explicit nonempty selections and `[]` remain authoritative run ceilings.

## Upgrade and rollback

Migration `0281_agent_kb_retrieval_options` adds only the non-null JSONB preferences column, with `{}` as its
stored default. It follows the existing `0263_agent_retrieval_mode` history and does not rewrite modes or other
agent state. Apply the migration before deploying readers. Downgrading drops saved search preferences.

The existing retrieval-mode runtime, query-count limits, authorization, provider-error behavior and model-context
fitting remain authoritative. No model call is made in tool-call-only mode for automatic KB enrichment.

## Regression contracts

- Preferences round-trip while preserving all three saved modes and KB assignments.
- Staged main/sub-agent previews honor the chosen mode and search options without mutating saved state.
- Tool-call-only runs skip automatic search. Prefetch never hides assigned or run-scoped KB tools; explicit empty KB scope still disables them.
- Query overrides preserve false/zero and expansion cannot exceed the typed budget.
- Root automatic recall does not narrow a delegated child's omitted selection; explicit empty/nonempty ceilings survive.

The PostgreSQL settings/migration tests, preview API tests, retrieval-mode tests, and streamed handoff tests own
these boundaries. Browser acceptance must use the matching SPA search settings and automatic-search switch. Saved `automatic` and `both` values remain accepted and both enable prefetch.


## New-agent default rollout and local comparison

Apply `0415_new_agent_retrieval_default` after `0414_wiki_citation_handles` before the new creator code. The migration
only changes the column default for future omitted values; it does not update rows. API create, internal service
create, code/decorator configuration and low-level new-row creation use the same Core default. System-agent
bootstrap preserves an existing row's saved mode. A rollback restores the old column default without rewriting
agents created meanwhile. Adopt the matching SPA creator; older clients that explicitly send `both` keep that choice.
No SDK pin, published method, deployment or hosted adoption is changed.

The offline comparison uses the production ingestion, persisted conversation history, HTTP chat preparation,
automatic retrieval, real tool execution and saved execution records on disposable PostgreSQL/Redis. Embeddings
are answered by a deterministic topic-vector transport; the chat provider is explicitly scripted to use an available
retrieval tool only when its required authored source facts are absent from the supplied input. No unmocked model
transport is permitted. Memory is held off to isolate knowledge retrieval. These are local policy/grounding checks,
not a measurement of a live model's probability of choosing the right tool, general answer accuracy or billed cost.

The five cases are greeting, direct KB question, contextual follow-up, history-only summary and a question requiring
two facts. Across the same five cases:

| Policy | Automatic searches | Explicit retrieval calls | Provider passes | Knowledge fact coverage |
| --- | ---: | ---: | ---: | --- |
| Tools only | 0 | 3 | 8 | 3 of 3 cases complete |
| Automatic and tools | 5 | 1 | 6 | 3 of 3 cases complete |
| Automatic only (historical policy) | 5 | 0 | 5 | 2 of 3 cases complete |

The contextual follow-up does not supply the subject in its latest message. Automatic search on that message does
not produce the required fact in this corpus; a contextual tool query does. Greeting and summary require no new
search. Tools only can add a provider round trip for a direct KB question, while both can answer directly from a
successful automatic result. Keep automatic and both available for workloads that favor that tradeoff. Query caches
and fixed synthetic usage mean these counts must not be represented as production embedding spend or latency.

The local evidence supports the adaptive new-agent policy while preserving opt-in automatic policies. Before a
consumer rollout, qualify its actual models, prompts, representative corpus, tool selection and latency; no such
hosted model-quality result is implied. The regression records the resolved default on the admitted user message,
uses no request override for the new default, and retains explicit overrides for the comparison policies.
