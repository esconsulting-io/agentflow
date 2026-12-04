# Changelog

All notable changes to AgentFlow Core are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow [Semantic Versioning](https://semver.org/)
with PEP 440 pre-release suffixes (`0.3.0a1`).

## Unreleased

The first public release. It contains:

- The FastAPI runtime: agents and sub-agents, tool dispatch with approvals, SSE streaming with stream recovery and
  cooperative cancellation, and the persistence outbox.
- Database-per-tenant PostgreSQL with pgvector, Alembic migrations, and tenant catalog convergence.
- Knowledge bases with retrieval, skills, prompt blocks, artifact types, mentions, and memory.
- The extension contract (`AgentFlowExtension`, loaded from `AGENTFLOW_EXTENSION_MODULES`) and a runnable example in
  `examples/hello_extension/`.
- Budget admission, usage accounting, and code-owned model pricing.

## [0.4.0] - 2026-12-04

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.3.0a211`: applies migrations declared not backward compatible: `0439_remove_mcp_credential_scope_policy`.

<!-- Release notes generated using configuration in .github/release.yml at v0.4.0 -->

### What's Changed
#### Other changes
* fix(load): stop reusing the seed coroutine's name for a cycle step by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2742
* Release 0.3.0rc1 by @github-actions[bot] in https://github.com/esconsulting-io/agentflow/pull/2747
* fix(mcp): refuse re-importing an imported MCP tool as 409 mcp_tool_already_imported by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2745
* ci(load): fit the CI chat load to the runner and hold chat turns to the CI count by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2741
* ci(stack-e2e): report failing tests and the job link in the Bugspray result by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2746
* e2e: declare changePaths for each Bugspray registered suite by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2748
* ci(registered-suites): make the Bugspray dispatch's non-stack suites run like ci.yml by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2743
* ci: record serial durations as the mean of module-sharded runs by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2744
* [ES-998] Stop budget recovery from filling Redis with obsolete receipts by @alecjuknievich in https://github.com/esconsulting-io/agentflow/pull/2706
* perf(chat): restore bounded history and prompt-memory reads by @alecjuknievich in https://github.com/esconsulting-io/agentflow/pull/2719
* perf(billing): restore atomic provider admission preparation by @alecjuknievich in https://github.com/esconsulting-io/agentflow/pull/2722
* [ES-1000] Render agent citations as readable links in Slack by @zero-stroke in https://github.com/esconsulting-io/agentflow/pull/2752
* perf: remove redundant SQL checkouts from chat turns by @alecjuknievich in https://github.com/esconsulting-io/agentflow/pull/2750
* fix(release): qualify complete baseline assets after startup enrollment by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/2754


**Full Changelog**: https://github.com/esconsulting-io/agentflow/compare/v0.3.0rc1...v0.4.0

## [0.6.0rc1] - 2026-12-04

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.5.0.dev1`: applies migrations declared not backward compatible: `0446_retire_gpt_image_15`.
>
> - From `0.5.0.dev2`: applies migrations declared not backward compatible: `0446_retire_gpt_image_15`.

<!-- Release notes generated using configuration in .github/release.yml at v0.6.0rc1 -->

### What's Changed
#### Other changes
* ci(release): cut a release candidate every weekday and promote it after one working day by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2767
* docs(release): count later dev-next builds that contain an rc toward its soak by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2769
* fix(release): wrap the evidence.py docstring to the 120-character limit by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2771
* Release 0.5.0rc1 by @github-actions[bot] in https://github.com/esconsulting-io/agentflow/pull/2770
* Add tenant-managed icon libraries and safe image delivery by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/2768


**Full Changelog**: https://github.com/esconsulting-io/agentflow/compare/v0.5.0rc1...v0.6.0rc1

## [0.5.0rc1] - 2026-12-04

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.4.0rc1`: applies migrations declared not backward compatible: `0446_retire_gpt_image_15`.
>
> - From `0.5.0.dev1`: applies migrations declared not backward compatible: `0446_retire_gpt_image_15`.
>
> - From `0.5.0.dev2`: applies migrations declared not backward compatible: `0446_retire_gpt_image_15`.

<!-- Release notes generated using configuration in .github/release.yml at v0.5.0rc1 -->

### What's Changed
#### Other changes
* perf(billing): restore legacy continuous drains and idle polling by @alecjuknievich in https://github.com/esconsulting-io/agentflow/pull/2718
* Release 0.4.0rc1 by @github-actions[bot] in https://github.com/esconsulting-io/agentflow/pull/2758
* perf(chat): restore live credentials and redaction fast paths by @alecjuknievich in https://github.com/esconsulting-io/agentflow/pull/2725
* Preserve completed runs through transient database admission by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/2760
* Retire GPT Image 1.5 and support GPT Image 2.6 by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/2761
* Fix embedding cache metric test credentials by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/2762
* Persist eval run names and unify reasoning defaults by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/2763
* Use agent-owned model and reasoning for delegated calls by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/2765
* feat(usage): report skill bundle and file usage by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/2766


**Full Changelog**: https://github.com/esconsulting-io/agentflow/compare/v0.4.0rc1...v0.5.0rc1

## [0.4.0rc1] - 2026-12-03

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.3.0a211`: applies migrations declared not backward compatible: `0439_remove_mcp_credential_scope_policy`.

<!-- Release notes generated using configuration in .github/release.yml at v0.4.0rc1 -->

### What's Changed
#### Other changes
* fix(load): stop reusing the seed coroutine's name for a cycle step by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2742
* Release 0.3.0rc1 by @github-actions[bot] in https://github.com/esconsulting-io/agentflow/pull/2747
* fix(mcp): refuse re-importing an imported MCP tool as 409 mcp_tool_already_imported by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2745
* ci(load): fit the CI chat load to the runner and hold chat turns to the CI count by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2741
* ci(stack-e2e): report failing tests and the job link in the Bugspray result by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2746
* e2e: declare changePaths for each Bugspray registered suite by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2748
* ci(registered-suites): make the Bugspray dispatch's non-stack suites run like ci.yml by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2743
* ci: record serial durations as the mean of module-sharded runs by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2744
* [ES-998] Stop budget recovery from filling Redis with obsolete receipts by @alecjuknievich in https://github.com/esconsulting-io/agentflow/pull/2706
* perf(chat): restore bounded history and prompt-memory reads by @alecjuknievich in https://github.com/esconsulting-io/agentflow/pull/2719
* perf(billing): restore atomic provider admission preparation by @alecjuknievich in https://github.com/esconsulting-io/agentflow/pull/2722
* [ES-1000] Render agent citations as readable links in Slack by @zero-stroke in https://github.com/esconsulting-io/agentflow/pull/2752
* perf: remove redundant SQL checkouts from chat turns by @alecjuknievich in https://github.com/esconsulting-io/agentflow/pull/2750
* fix(release): qualify complete baseline assets after startup enrollment by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/2754

### New Contributors
* @github-actions[bot] made their first contribution in https://github.com/esconsulting-io/agentflow/pull/2747

**Full Changelog**: https://github.com/esconsulting-io/agentflow/compare/v0.3.0rc1...v0.4.0rc1

## [0.3.0rc1] - 2026-12-03

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.3.0a211`: applies migrations declared not backward compatible: `0439_remove_mcp_credential_scope_policy`.

<!-- Release notes generated using configuration in .github/release.yml at v0.3.0rc1 -->

### What's Changed
#### Other changes
* docs(release): automatic Syncly pin PRs by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2709
* release: rc and stable channels, promotion, Release PRs and manifest v2 (stage 3) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2710
* fix(worker): admit completion batches that carry no operation by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2712
* fix(kb): insert the KB row before uploading its originals on create-from-files by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2713
* test(e2e): stack E2E on main: per-PR lane, release-gate workflow, Bugspray suites, nightly real-provider lane by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2716
* Bump lxml-html-clean to 0.4.7 (CVE-2026-141555) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2729
* ci: fold small policy jobs into lint and test, run 14 database shards by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2715
* ci: run load profiles nightly instead of on PRs, retire shared alpha reconciliation by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2728
* fix(tenants): drop a force-deprovisioned database WITH (FORCE) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2726
* release-cut: full e2e before tagging, self-derived rehearsal baselines, prominent migration risk by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2717
* chore(bugspray): point suites at every flow their tests exercise by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2731
* ci: run the mutation gate, maintenance model and sandbox smoke only when their code changes by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2727
* ci: run the safety replay on PRs only when the eval code it replays changes by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2732
* Release rehearsal: upgrade a tenant populated through each baseline's own API by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2734
* test(stack-e2e): fix the real-provider journeys' tool and KB assertions by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2739
* chore(bugspray): declare the runner-local environment the registered-suites policy provides by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2740
* ci(stack-e2e): make Bugspray the only per-PR e2e gate by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2730
* test: move database-free tests to the unit lane and refresh serial durations by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2733
* test: build the session database while pytest collects by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2736
* fix(load): make load profiles green: local stack, real-turn seeding, harness drift, measured budgets by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2714
* ci: trim fixed setup in the database shards by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2735
* ci: shard database tests by whole module so each shard imports only its own by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2737


**Full Changelog**: https://github.com/esconsulting-io/agentflow/compare/v0.3.0a216...v0.3.0rc1

