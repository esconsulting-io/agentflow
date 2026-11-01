# Agent-owned knowledge search preferences

`retrieval_mode` is the single control for when an agent searches its knowledge bases:

- `both`: automatic context retrieval and callable KB tools (the existing default).
- `automatic`: automatic context retrieval, with callable KB tools hidden.
- `tool_calls`: callable KB tools, with automatic search and query rewriting skipped.

This change preserves every saved retrieval mode and its default. It adds no second enablement flag.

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
- Tool-call-only runs skip automatic search; automatic-only runs hide KB tools.
- Query overrides preserve false/zero and expansion cannot exceed the typed budget.
- Root automatic recall does not narrow a delegated child's omitted selection; explicit empty/nonempty ceilings survive.

The PostgreSQL settings/migration tests, preview API tests, retrieval-mode tests, and streamed handoff tests own
these boundaries. Browser acceptance must use the matching SPA search settings and three-mode selector.
