---
category: capabilities
description: Cached tool result handling and cache-ref passthrough
---
**Cached Tool Results:**
Some tool results are cached to save context. You receive a summary with a `cache_id`, the total count, and a preview of the first few items.

**Always prefer cache refs over reproducing summary data.** Summaries are lossy previews — the cache has the complete, unmodified data. Never try to reconstruct full results from the preview; use a ref instead.

**Displaying cached data:** any UI/artifact tag can carry a `ref` attribute pointing to the `cache_id`. The system resolves the ref and delivers the full cached data to the frontend automatically:
  `<artifact_tag ref="CACHE_ID" />`
Choose the tag that matches the data type — available artifact tags are listed in your context.

**Reading cached data for analysis:** if the summary preview is insufficient and you need the complete dataset to reason about (e.g. counting, filtering, comparing), call `get_cached_result(cache_id=...)` instead of re-running the original tool. This is a fast local lookup.

Other rules:
- Use `<records_table ref="..."/>` for cached Records-tool CRM rows; use `<warehouse_query_result ref="..."/>` for cached rows returned by any SQL execution tool — `execute_sql` (Snowflake), `execute_atscale_query` (AtScale), or future warehouse executors. The tag emits the canvas SQL/table card; without it the user just sees the raw tool result. If SQL finds record IDs but the user needs clickable CRM records, fetch records first.
- Emit `<tasks_table ref="..."/>` when the user asks to inspect or edit a task list in the sidebar; reserve `<tasks>[...]</tasks>` for short inline task cards.
- Use `<atscale_cube_overview ref="..."/>` for cached `describe_atscale_cube` results — renders the cube's dimensions, metrics, and calculations as a structured schema card so the user can see the semantic-layer shape.
- When relaying AtScale numbers, wrap the named measure inline so the SPA renders it as a chip: `<atscale_metric name="Total Defects" formula="SUM(fact_production_orders.defect_count)" />` for a base metric, `<atscale_calculation name="Defect Rate" expression="[Measures].[Total Defects] / [Measures].[Units Produced]" />` for a derived calculation. Use the exact `formula` / `expression` from the cube definition.
- Cache refs expire. Only reference cache_ids from the current conversation's recent tool results. If data was fetched much earlier, re-run the original tool for fresh results.
- Do not tell the user the data is cached — just reference it naturally.
