# Production-Readiness Review — Changelog

A running log of every code change merged out of the Phase-1 review effort.
One row per merged change. Entries written after the change lands, not
while it's in flight.

| Date | Branch / PR | Summary | Rationale | Tier |
|---|---|---|---|---|
| 2026-04-22 | #314 | Customer content extension — discover skills + artifacts via `ADDITIONAL_CONTENT_PATHS` | W1.9 customer extension symmetry | Wave 1 |
| 2026-04-22 | #315 | KB hardening — delete-then-insert on re-ingest + per-row `embedding_dim` tracking | W1.3 + W1.4 bundled | Wave 1 |
| 2026-04-22 | #317 | Streaming outbox — route 3 hot-path writes through persistence outbox | W1.6 streaming durability | Wave 1 |
| 2026-04-22 | #318 | `/api/v1/*` dual-mount routers alongside legacy paths | W1.10 URL alias phase | Wave 1 |
| 2026-04-22 | #319 | Multi-tenant isolation test suite (conversations + KBs + artifacts) | W1.5 first cut | Wave 1 |
| 2026-04-22 | #322 | Normalise PK columns to `id` across 10 tables | Hygiene surfaced during W1.5 seed work | Wave 1 |
| 2026-04-22 | #323 | KB registry cache hit/miss metrics | W2.7 (KB side) | Wave 2 |
| 2026-04-22 | #324 | Wave 1 cleanup bundle — tenant-fair prompt-block eviction, SSE shutdown hook, context-var leak asserts, `InvalidPreviousResponseIdError` docs | W1.2 + multi-tenant fairness + deploy reliability | Wave 1 |
| 2026-04-22 | #325 | Fix security test seed helpers for PK rename (dev regression) | Unblock CI after #322 ↔ #319 interaction | Wave 1 |
| 2026-04-22 | #326 | Persist partial artifact on streaming failure instead of discarding | W2.2 artifact partial-rescue | Wave 2 |
| 2026-04-22 | #327 | Thread cancellation token into sub-agent execution | W2.3 sub-agent cancellation | Wave 2 |
| 2026-04-22 | #328 | Extract `_park_and_commit` to dedupe outbox park-on-error paths | Post-#317 refactor surfaced during self-review | Wave 1 |
| 2026-04-22 | W2.9 | Delete legacy URL paths — `/api/v1/*` is the one true shape (closes loop on #318 dual-mount) | W2.9 — scope simplified: no prod yet, no back-compat needed | Wave 2 |
| 2026-04-22 | W3.5 | Delete dead endpoints — `/api/v1/llm/cache/{stats,clear}`, `/api/v1/artifacts/{id}/schedule-meeting`, deprecated `PUT /api/v1/agents/{id}/attachments/{file_id}` | W3.5 — pre-production, no deprecation window; review/api.md §4 audit | Wave 3 |

**Wave 1 status:** Complete (W1.1 webhook auth already live; W1.2/W1.6/W1.7/W1.8 verified in place on dev; W1.3–W1.5, W1.9–W1.10 shipped above).

**Wave 2 status:** 4 of 9 items shipped (W2.2, W2.3, KB half of W2.7, W2.9). Remaining: W2.1, W2.4, W2.5, W2.6, W2.7 (Anthropic-cache half), W2.8.
