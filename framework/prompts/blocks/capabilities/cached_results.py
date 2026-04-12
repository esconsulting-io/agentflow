"""Prompt block describing cached tool result behaviour for agents."""

from framework.prompts.block_registry import static_block

CACHED_RESULTS = static_block(
    "cached_results",
    (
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
        '  `<artifact_tag ref="CACHE_ID" />`\n'
        "Choose the tag that matches the data type — available artifact "
        "tags are listed in your context.\n\n"
        "**Reading cached data for analysis:** if the summary preview is "
        "insufficient and you need the complete dataset to reason about "
        "(e.g. counting, filtering, comparing), call "
        "`get_cached_result(cache_id=...)` instead of re-running the "
        "original tool. This is a fast local lookup.\n\n"
        "Other rules:\n"
        '- Emit `<records_table>` instead of `<table ref="..."/>` when '
        "the user asks to see a view of their accounts, opportunities, or "
        "contacts.\n"
        "- Cache refs expire. Only reference cache_ids from the current "
        "conversation's recent tool results. If data was fetched much "
        "earlier, re-run the original tool for fresh results.\n"
        "- Do not tell the user the data is cached — just reference it "
        "naturally."
    ),
    category="capabilities",
    description="Cached tool result handling and cache-ref passthrough",
)
