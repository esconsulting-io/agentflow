# Recorded usage attribution

Agent runs bind their resolved database ID and runtime name before provider admission. New dispatch evidence captures
that pair, and immediate settlement or a later attempt reload uses it without consulting a later execution context.
The optional evidence field is additive: older attempt readers ignore it, and attempts created before it remain
readable. Missing historical identity is not reconstructed from today's agent catalog.

Both usage summaries and detailed metrics group provider requests by the recorded agent ID. Name-only records remain
separate historical buckets; an agent created later with that name does not own them. A conversation link alone does
not attribute utility work to its current agent. Platform `System` work remains distinct, and embedding requests stay
in provider totals outside the agent breakdown. The existing aggregate DTO has one name per recorded ID, selected
from its recorded names; per-event detail retains each original name. No ledger events or adjustments are rewritten.
Conversation/tool activity still describes the actual activity owner and is not evidence that it made a provider call.

`agentflow_core/database/usage_reporting.py` owns this shared read projection. It adds no I/O. Existing channel reporting
resolves current bot display metadata in one authorized tenant-scoped bulk query; it does not establish agent spend
ownership. Neither query performs a per-row lookup.

Reporting projection version 3 removes the former name-based identity join from daily and hourly buckets. During a
mixed worker rollout, affected reports return retryable 503 until existing workers rebuild those buckets from the
ledger. Each worker transaction rebuilds at most one hour or one closed day. Hourly workers also repair obsolete
versions, and all date boundaries are explicitly UTC even when the database session uses another timezone. Complete
the worker rollout and allow these bounded repairs before expecting all historical dashboard windows to be ready.
Rolling back to a name-resolving reader would restore the attribution defect; retaining the immutable ledger allows
another forward rebuild without rewriting charges.

The authoritative regression is `test_usage_attribution_preserves_recorded_identity_across_rename_and_name_reuse`:
raw-tail/hourly/daily reports agree across rename/name reuse, preserve System/unattributed work and original ledger
rows, reject an old worker's projection, and recover after bounded repair. The native dispatch test in
`test_usage_agent_dispatch_attribution.py` exercises actual funded admission, local HTTP transport, receipt settlement
and durable attempt reload while later execution metadata changes. These are local PostgreSQL/Redis fixtures, not
live provider requests or fleet rollout evidence.

## Exact money and retained v1 projections

Accounting, admission and saved caps use decimal values. The v1 reporting API retains its published JSON numeric
fields alongside `*_exact` decimal strings. Numeric values can round: `80000000.00000002` becomes
`80000000.00000001` in a binary-float projection. Consumers doing arithmetic or editing caps must use the exact
string. A missing exact amount is unavailable information, never evidence of zero spending. Nullable prices distinguish
an explicit unknown value (`null`) from a missing field.

The SDK rejects missing or malformed exact amounts rather than supplying `"0"`; valid strings retain all digits,
including negative adjustments. Current v1 budget parsers also require numeric companions. Removing those fields or
changing their type in place would break the published contract. Retaining this one response projection does not
retain the removed legacy budget admission/accounting paths. There is no second ledger or float-based budget lane.

## Operational metrics and exact historical percentiles

Cost summaries use completed UTC-day rollups plus the canonical current tail. Operational metrics retain exact
historical latency percentiles over recorded execution rows, including the explicitly requested all-history range.
The reporting query group bounds concurrent database work; managed admission pools always share that gate. Repeated
unfinished equal latency-stage reads share one task without caching a completed result. Reports retain explicit
unavailable/timeout failures, never substitute partial values or zero. Deployment settings can impose a finite metrics
deadline; it is disabled by default so requested historical work may finish.

The current report combines exact ledger totals and per-model percentile groups into one query, and feedback
breakdowns into one scan. The qualified seven-day report uses at most twenty statements. This bounds round trips,
not all-history row reads or response time. No bounded-latency claim is made for an all-history scan. Merging daily
percentiles cannot produce an exact global percentile; adding sketches would introduce approximation, a new maintained
store and a backfill/rebuild contract. Those are deliberately not introduced without a measured reporting latency
requirement and an accepted accuracy bound. File-size-only route splits are outside this remediation's scope.
