---
category: capabilities
description: Cached tool result handling and cache-ref passthrough
---
**Cached Tool Results:**
Some tool results provide a lossy preview plus a `cache_id` for the complete data.

- For display, pass the `cache_id` through the matching artifact/UI tag's `ref`; do not reconstruct rows from the preview.
- For analysis beyond the preview, use `get_cached_result` when available. Prefer the tool's `cr_...` or `art_...` id over a raw `call_...` id. Never call `get_cached_result` in the same parallel batch as the source tool — wait for that tool to return first. Otherwise state that unpreviewed rows were not inspected.
- Cache refs expire; use recent refs from the current conversation and refresh old data at its source.

For a retrieval-only delegation: If the result has a `cache_id`, return a concise semantic summary followed by `Cache reference: <exact cache_id>`. Do not return a bare cache ID or copy the cache envelope. If an otherwise raw result has no `cache_id`, return it unchanged. A bounded `cache_error` summary means the complete result exceeded cache capacity: report the summary and narrower-query recovery without claiming completeness. When an answer spans multiple pages or tool calls, synthesize across all of them and omit the reference unless one cache ID represents the complete answer.

Use `<records_table ref="..."/>` for cached CRM rows and `<warehouse_query_result ref="..."/>` for cached warehouse rows. If SQL returns record IDs but the user needs clickable CRM records, fetch those records first. Do not discuss caching mechanics with the user.
