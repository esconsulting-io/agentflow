# Native thinking history

An authored agent can select how much prior thinking Anthropic retains in its model context:

```json
{
  "llm_config": {
    "model": "anthropic/claude-sonnet-4-6",
    "reasoning": {"mode": "effort", "effort": "low"},
    "thinking_history": 2
  }
}
```

Use agent create or PATCH with this `llm_config`. `thinking_history` accepts a positive int32 (recent assistant
turns) or `"all"`. Null in a PATCH clears the override; omission leaves the provider's model-specific default.
This setting controls retention, independently of whether reasoning is enabled on the current request. The
Anthropic definition of a turn includes an in-progress tool loop; a tool-result-only user message continues that turn.

The setting is supported only for code-catalogued first-party `anthropic/` models with a thinking mechanism.
OpenAI, Bedrock, OpenRouter, and other routes are rejected. Authoring validates an explicit model and runtime
validates the resolved model again, including model-policy fallback or per-call model changes. To change providers,
clear the policy in the same PATCH. Bundled agents retain their existing tenant-editable configuration restrictions.

The TypeScript SDK accepts the same setting through `agents.create` / `agents.update` and retains it in ordinary
detail responses and portable exports. Portable import preserves it through normal configuration validation.

The adapter emits `context_management.edits` with `clear_thinking_20251015`, an explicit `keep`, and the
`context-management-2025-06-27` beta header. Existing beta headers and cache-control breakpoints are preserved.
Complete and streaming calls share this codec. The setting never clears or rewrites AgentFlow's canonical signed
thinking, persisted conversation history, or checkpoint history. Full signed history is replayed; Anthropic applies
its context edit server-side.

Context fitting, local preview, and reservation continue to use the full outgoing history. They do not subtract
anticipated provider-side savings, so enabling clearing cannot expand the admitted context or reduce the preflight
reservation on the assumption that the provider will clear content. The native request observer retains the exact
context-management directive. Settlement uses the provider's reported input, output, cache-read, and cache-write
usage. Clearing can invalidate a cached prefix; the existing cache-write ceiling still applies. This capability adds
no server tool or container operation and therefore no new non-token fee dimension.

Protocol and pricing references, verified November 29, 2026:

- [Anthropic context editing](https://platform.claude.com/docs/en/build-with-claude/context-editing)
- [Anthropic pricing](https://platform.claude.com/docs/en/about-claude/pricing)

The regression in `tests/integration/test_agent_portability.py` authors, reloads, exports, and executes two turns
against recorded native HTTP with real disposable PostgreSQL. It protects exact beta/body emission, rejected
cross-provider updates, and signed replay from persisted history. Component coverage checks complete-response
encoding together with existing tools/cache breakpoints and `"all"` retention. These are offline protocol proofs;
they do not claim a live Anthropic request or observed live token savings.

The capability audit also found that native Anthropic document blocks and Responses `input_file` blocks already
have codec support. Ordinary uploaded non-image documents still enter the chat through extracted document text;
codec acceptance alone is not an uploaded native-PDF workflow. Signed thinking decode/replay is already supported.
Paid server tools, general tool-result clearing, and a new native-file upload workflow remain separate capabilities.
