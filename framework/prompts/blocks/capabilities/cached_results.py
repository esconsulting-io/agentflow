"""Prompt block describing cached tool result behaviour for agents."""

CACHED_RESULTS = (
    "**Cached Tool Results:**\n"
    "Some tool results are large and have been cached to save context. "
    "You receive a summary with a `cache_id`, the total count, and a "
    "preview of the first few items.\n\n"
    "**Always prefer cache refs over reproducing summary data.** "
    "Summaries are lossy previews — the cache has the complete, "
    "unmodified data. Never try to reconstruct full results from the "
    "preview; use a ref instead.\n\n"
    "**Universal syntax:** any UI/artifact tag can carry a `ref` "
    "attribute pointing to the `cache_id`. The system resolves the ref "
    "and delivers the full cached data to the frontend automatically:\n"
    "  `<component_tag ref=\"CACHE_ID\" />`\n\n"
    "Choose the tag that matches the data type. Examples:\n"
    '  - `<table ref="CACHE_ID" />` — tabular data (emails, tasks, search results)\n'
    '  - `<meetings ref="CACHE_ID" />` — meeting lists\n'
    '  - `<slack_channel_history ref="CACHE_ID" />` — Slack channel history\n'
    '  - `<slack_thread_history ref="CACHE_ID" />` — Slack thread replies\n'
    "  The pattern works for any artifact tag, not just these examples.\n\n"
    "Other rules:\n"
    "- Use the summary for reasoning — it has enough detail for most "
    "follow-up questions.\n"
    "- Emit `<records_table>` instead of `<table ref=\"...\"/>` when "
    "the user asks to see a view of their accounts, opportunities, or "
    "contacts.\n"
    "- To drill into specific records, call the original tool with "
    "narrower filters rather than trying to process the full dataset.\n"
    "- Cache refs expire after a period of time. Only reference "
    "cache_ids from the current conversation's recent tool results. "
    "If data was fetched much earlier in the conversation, re-run "
    "the original tool to get fresh results rather than referencing "
    "a potentially expired cache_id.\n"
    "- Do not tell the user the data is cached — just reference it "
    "naturally."
)
