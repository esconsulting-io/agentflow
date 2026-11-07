# AgentFlow Evals plans

- [Current-state audit and PR inventory](Evals-Current-State-Audit.md) — implementation evidence, scope changes, legacy Cloudflare comparison, and the open cross-repository PR stack as of 2026-09-26.
- [Recommended next work](Evals-Next-Work-Plan.md) — a staged, testable route from the current MVP to a dependable evaluation workflow, with unresolved product decisions called out.
- [Cumulative PR execution plan](Evals-Rebuild-Execution-Stack.md) — accepted architecture vocabulary, earlier acceptance records, known risks, and the first run-matrix contract.
- [Spend policy and worker-fleet bound (Gate 5)](Evals-Spend-And-Fleet-Bound.md) — enforced per-call budget admission, the run preflight, the spend decision memo, the deployed fleet bound, operator acceptance, and the Gate 6 exposure estimate and runbook.
- [Rebuild baseline](Evals-Rebuild-01-Baseline.md) — the first database-backed turn and its verification record.
- [Pricing provider matrix](Pricing-Provider-Matrix.md): provider × pricing mode × stream × outcome, with the test that covers each spend path or the reason it is untested (2026-09-26).
- [Budget accounting under load](Budget-Accounting-Load-Verification.md) — September 26 historical measurements and findings, with the current disposable accounting-runner entrypoint; historical results are not current qualification.

The original September 2026 requirements and Phase 0 plan are preserved on the checkpoint commit [d18705a8d](https://github.com/esconsulting-io/agentflow/tree/d18705a8d7edb20e276c9dc9b6118cac3d64c727): [PRD](https://github.com/esconsulting-io/agentflow/blob/d18705a8d7edb20e276c9dc9b6118cac3d64c727/docs/plans/AgentFlow-Evals-PRD.md), [Phase 0 plan](https://github.com/esconsulting-io/agentflow/blob/d18705a8d7edb20e276c9dc9b6118cac3d64c727/docs/plans/Evals-Phase-0-Plan.md), and [original index](https://github.com/esconsulting-io/agentflow/blob/d18705a8d7edb20e276c9dc9b6118cac3d64c727/docs/plans/README.md). The current-state audit explains which proposals were intentionally changed, which remain future work, and which are not yet proven.

PR state is time-sensitive. The audit is a snapshot, not a merge approval or a claim that the dirty local worktrees match every remote PR head.
