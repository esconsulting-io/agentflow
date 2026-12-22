# Context-window fitting

Each agent request counts system instructions, tool definitions and provider-visible history before dispatch.
The combined input and output must fit `HISTORY_COMPACTION_THRESHOLD_PCT` of the model window (90% by default).
The configured output ceiling remains capped at half that budget.

- With no explicit `max_tokens`, reserve up to 32,768 tokens plus any explicit numeric thinking budget, bounded
  by the ceiling. Send the largest output limit that fits the remaining space, up to the original ceiling.
- An explicit request limit takes precedence over the agent setting. Reserve the entire resolved explicit ceiling.
- Recalculate the sent limit from the assembled input on each open, including after compaction.

For a 272,000-token window and a 122,400-token default ceiling, a short prompt can still generate 122,400 tokens.
At 180,000 input tokens the provider receives a 64,800-token limit. Above 212,032 input tokens the guard tries
attachment deferral and then one history compaction. It rejects a request that still cannot fit.

Attachment fitting tries older user turns first. It retains a file manifest, skips larger replacement notices and
keeps changes only when measured tokens decrease. Rebuilding history can restore bodies, so the guard fits attachments
again after compaction. Tool and assistant messages and the stored transcript remain unchanged.

Regression coverage in `tests/component/agents/test_agent_chat_context_budget.py` checks the actual provider arguments,
the one-token boundary, explicit overrides, checkpoint rebuilding and rejection before sending an oversized request.

Internal seq and citation-source bookkeeping use the shared `HISTORY_BOOKKEEPING_KEYS` contract. Direct LLM service
dispatch applies `MESSAGE_PROVENANCE_KEYS`, which additionally removes durable citation authority/format metadata if a
caller supplies it. Agent history/checkpoint comparisons retain their existing two-key exclusion. Provider-specific
reasoning replay retains its separate validation. This boundary introduces no transcript schema or persisted-history change.
