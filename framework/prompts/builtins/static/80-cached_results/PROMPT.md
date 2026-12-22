---
category: capabilities
description: Cached tool result handling and cache-ref passthrough
---
**Cached Tool Results:**
Some tool results provide a summary labeled `lossy` plus a `cache_id` for the complete data.

- For display, bind the `cache_id` with `ref` as the selected chart, table or metric type's spec describes. A
  cache ID supplies data, not the chart's schema. Use data refs only where the specification allows them.
  `<artifact ref>` takes only `art_...` ids, never a `cr_...` id. Do not reconstruct
  rows from the preview.
- A summary with `row_count`, `columns` and `sample_rows` is a dataset profile. Narrate only numbers present in it
  (counts, min/max/sum, peak rows). Describe what the chart covers using `covered_range` (else `time_range`). When
  `requested_range` is wider, say plainly the data covers only the covered span. State what the source holds overall
  only from `available_range`, and never infer it from your own query window. Periods listed in `partial_periods`
  are clipped buckets: never present them as a low, peak or trend.
- Use the visible result when it suffices. For missing details in a summary, preview or evicted result, use
  `get_cached_result` if available. Request only the needed path or page using the returned cache ID.
  Follow pagination when necessary. Never claim to have inspected unseen rows.
- Issued refs backed by a saved complete result remain readable in their active conversation; cache-copy expiry does not refresh that snapshot. Refresh old data at its source only when the request calls for fresh data.

Artifact events in history may also include a compact summary and preview excerpt beside the `art_...` id. Use that
preview for facts it contains, and fetch the full artifact only when needed for omitted content.

When delegated, summarize the result and include requested rows. If one cache ID represents the complete
answer, end with `Cache reference: <exact cache_id>` for the parent. Otherwise synthesize across results.
Keep cache IDs and internal metadata out of user-facing prose.
