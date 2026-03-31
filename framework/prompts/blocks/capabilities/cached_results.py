"""Prompt block describing cached tool result behaviour for agents."""

CACHED_RESULTS = (
    "**Cached Tool Results:**\n"
    "Some tool results are cached to save context. "
    "You receive a summary with a `cache_id`, the total count, and a "
    "preview of the first few items.\n\n"
    "**Always prefer cache refs over reproducing summary data.** "
    "Summaries are lossy previews — the cache has the complete, "
    "unmodified data. Never try to reconstruct full results from the "
    "preview; use a ref instead.\n\n"
    "**Displaying cached data:** any UI/artifact tag can carry a `ref` "
    "attribute pointing to the `cache_id`. The system resolves the ref "
    "and delivers the full cached data to the frontend automatically:\n"
    "  `<component_tag ref=\"CACHE_ID\" />`\n\n"
    "Choose the tag that matches the data type. Examples:\n"
    '  - `<table ref="CACHE_ID" />` — tabular data (emails, tasks, search results)\n'
    '  - `<meetings ref="CACHE_ID" />` — meeting lists\n'
    '  - `<calendar start_date="..." end_date="..." view="week" ref="CACHE_ID" />` — calendar views\n'
    '  - `<slack_channel_history ref="CACHE_ID" />` — Slack channel history\n'
    '  - `<slack_thread_history ref="CACHE_ID" />` — Slack thread replies\n'
    '  - `<account_health ref="CACHE_ID" />` — account health assessment\n'
    '  - `<account_summary ref="CACHE_ID" />` — account summary\n'
    '  - `<account_recommendations ref="CACHE_ID" />` — account recommendations\n'
    '  - `<company_news ref="CACHE_ID" />` — company news digest\n'
    '  - `<account_activity_timeline ref="CACHE_ID" />` — account activity timeline\n'
    '  - `<contact_activity_timeline ref="CACHE_ID" />` — contact activity timeline\n'
    '  - `<records_table ref="CACHE_ID" />` — records table\n'
    "  The pattern works for any artifact tag, not just these examples.\n\n"
    "**Reading cached data for analysis:** if the summary preview is "
    "insufficient and you need the complete dataset to reason about "
    "(e.g. counting, filtering, comparing), call "
    "`get_cached_result(cache_id=...)` instead of re-running the "
    "original tool. This is a fast local lookup.\n\n"
    "Other rules:\n"
    "- Use the summary for reasoning — it has enough detail for most "
    "follow-up questions.\n"
    "- For cache-ref artifact tags like activity timelines, emit the "
    "self-closing `ref=\"CACHE_ID\"` form and let the system resolve the "
    "payload. Do not hand-write inline JSON for cached artifact data.\n"
    "- Emit `<records_table>` instead of `<table ref=\"...\"/>` when "
    "the user asks to see a view of their accounts, opportunities, or "
    "contacts.\n"
    "- Cache refs expire after a period of time. Only reference "
    "cache_ids from the current conversation's recent tool results. "
    "If data was fetched much earlier in the conversation, re-run "
    "the original tool to get fresh results rather than referencing "
    "a potentially expired cache_id.\n"
    "- Do not tell the user the data is cached — just reference it "
    "naturally."
)
