# Topic feature review

This review covers Topics, Explorer, Agent Lab handoff, and Analytics together. The former stacked analytics PRs did not run full CI because their targets were feature branches; delivery now targets main in each repository.

## Corrections and deletions

- Removed the discarded Processing card's API status object and backlog queries. Catalog reads drop from seven SQL statements in two sessions to two statements in one session; no historical scan occurs on a catalog read. Worker progress, last errors, and metrics remain durable.
- Removed the superseded positive-only, negative-only, and mixed feedback filters across API, service, database, UI, and their redundant test cases. Feedback counts rated responses; Explorer returns conversations containing those ratings.
- Unchanged settings saves preserve the catalog revision and next scheduled run. A harmless repeat save no longer throws away a paid classification.
- The colors migration downgrade removes its concurrently built index, and upgrade remains resumable after an interrupted index build.
- The topic schema downgrade refuses while dispatch markers or assignments exist (paid-work evidence), and otherwise drops the unused tables and helper default so later migrations' rollback tests can pass through it.
- Model output cannot create another reserved Other category. Invalid output fails at the response boundary without a second paid attempt.
- Removed the unused transcript subset argument and reflective feedback accumulation. Kept explicit positive and negative fields.
- Escaped untrusted names in the existing shared line-chart HTML legend. Restored the shared dropdown pill width constraint accidentally removed during topic badge work.
- Removed an unused selection event added to the old horizontal-chart component.

## Regression coverage decisions

Keep PostgreSQL coverage for concurrent claims, historical eligibility, single daily admission, bounded attempts, retry fencing, dispatch uncertainty, cancellation, source/catalog edits, atomic assignment, deletion cascades, and interrupted migration recovery. These protect distinct persistence and cost failures; replacing them with mock-only tests would lose coverage.

Strengthen the existing success test with a repeat settings save during an in-flight classification, asserting its schedule and result survive. Strengthen the actual migration test with downgrade and re-upgrade. Removing the no-op guard was tested locally and causes the strengthened settings test to fail; restoring it passes.

Frontend: replace the sidebar metadata inventory assertion with actual navigation actions for all three sections. Exercise the real feedback component inside the analytics page's drill-through test, rather than injecting its event directly. Make the parent-owned model test click Send and observe submission instead of only checking button attributes. Test HTML legend output for both marker styles; removing escaping must produce an image element and fail. Chart-library rendering remains covered by authenticated browser verification, not mocked component output.

The full frontend suite is not graded by test count. These reviewed workflow tests remain evidence-limited for real SVG interactions and live provider execution; browser checks and the existing provider-backed worker verification cover those separately.

## Deliberate limits

No new worker, reconciliation loop, embedding, or model calls are introduced by analytics or this cleanup. At most ten candidates are selected per daily/weekly run. Uncertain paid dispatch is not retried automatically. Process death can leave a durable claim unprocessed; avoiding duplicate paid calls remains the intentional tradeoff. Terminal progress lives until its conversation is deleted, preventing repeated classification. Catalog edits intentionally invalidate an in-flight result when classification policy changes.

The assignment endpoint remains paginated at 100 IDs per request with concurrency one. The prior review suggestion to add Promise.all and partial-result fallback is declined: it increases complexity and can hide missing classifications. Analytics uses two aggregate queries plus its statement-timeout command, independent of topic count. Candidate scans have a two-second limit; analytics statements have a five-second limit.
