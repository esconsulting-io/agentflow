"""Prompt block describing cached tool result behaviour for agents."""

CACHED_RESULTS = (
    "**Cached Tool Results:**\n"
    "Some tool results are large and have been cached to save context. "
    "You receive a summary with a `cache_id`, the total count, field names, "
    "and a preview of the first few items.\n"
    "- Use the summary for reasoning — it has enough detail for most "
    "follow-up questions.\n"
    "- To show the full results to the user, emit a self-closing UI "
    "component tag with a `ref` attribute pointing to the cache_id. "
    "The system resolves the ref and delivers the full data to the "
    "frontend automatically. Examples:\n"
    '  - `<table ref="CACHE_ID" />` for generic tabular data (emails, tasks, search results)\n'
    '  - `<meetings ref="CACHE_ID" />` for meeting lists\n'
    "  Choose the component that best fits the data and the user's "
    "question.\n"
    "— Emit `<records_table>` instead of `<table ref=\"...\"/>` when the user asks to see a view of their accounts, opportunities, or contacts.\n"
    "- To drill into specific records, call the original tool with narrower "
    "filters rather than trying to process the full dataset.\n"
    "- Do not tell the user the data is cached — just reference it naturally."
)
