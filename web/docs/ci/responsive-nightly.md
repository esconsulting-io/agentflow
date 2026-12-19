# Responsive coverage

Post-merge full-functional validation retains all
functional, authorization, privacy, recovery and concurrency scenarios. Explicit
layout-only cases are tagged `@responsive-only`; wide/narrow matrices are tagged
`@viewport-matrix`. The functional lane runs each matrix's original wide values;
nightly runs its original smaller values and every responsive-only case. Local
runs default to `all`, preserving the original complete behavior.

A phone workflow with unique business assertions stays in the required release
check. Changing such a workflow to a desktop viewport altered its navigation and
state transitions in the trial, so it was not used as a shortcut. Mixed sequential
workflows that have not been partitioned also stay required. This first split
moves explicitly classified responsive coverage, not every test mentioning a
phone. No test is deleted, retried or marked skipped.

The initial recorded split contained 2,516 cases: 2,477 functional and 97 nightly,
including 58 cases with separate matrix values in both lanes. The original
2,450-case suite gained two harness/security guards; one title case's 46 existing
route/width scenarios became 46 independently scheduled cases. All five assertions
per title scenario remain. Later main changes add functional coverage; the
uncertain-model recovery matrix now gives each of its fifteen scenarios a fresh
browser context, and a font guard verifies all shipped typefaces without external
font hosts. Wide assertions in mixed layout cases stay required;
only their phone portions move to nightly. The coverage command rejects a missing,
unexpected or duplicate case. The lane helper rejects an empty matrix rather
than allowing a callback with no scenarios to pass. Matrix partitions preserve
all original dimensions; hardcoded operation counts now follow the chosen values.

Local and real runner timings are recorded with the CI implementation evidence;
discovery counts alone are not execution or latency claims.
Nightly runs at 07:43 UTC on the existing eight two-core runner slots; no new
service, larger runner, live identity or database is introduced.

A new manual dispatch or next-day schedule cannot replace a failed, cancelled or
unfinished nightly result on the same revision. The same six-control history
guard used by full/affected validation runs independently in each nightly shard;
a new source revision remains eligible. No new secret is needed.
