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

