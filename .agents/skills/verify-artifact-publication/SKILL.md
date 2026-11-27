---
name: verify-artifact-publication
description: Verify private candidate artifact writes, reflection or blocking response acceptance, Stop, child presentation, and revision conflicts after changes to the agent turn or artifact publication paths.
---

# Verify artifact publication

A candidate must not create or change a public artifact before acceptance; rejecting or stopping it preserves the previously published content. Otherwise a user can read a rejected report, or lose their accepted report before review finishes.

## Run

Use Python 3.11 and the locked dependencies. Set `DATABASE_URL` to a disposable PostgreSQL 16/pgvector server with permission to create test databases. Set `REDIS_URL`, `BUDGET_TEST_REDIS_URL`, and `PROVIDER_ACCOUNTING_TEST_REDIS_URL` to an isolated Redis database. The chat and judge adapters are scripted; use `OPENAI_API_KEY=dummy-openai-key-for-testing` and `AWS_EC2_METADATA_DISABLED=true`, with no external provider traffic. Set `CI_FAIL_ON_SKIP=1`.

Set `ARTIFACT_PUBLICATION_TLC_JAR` to TLC 1.8.0 from the official TLA+ release. The runner verifies SHA-256 `67f9575c3b9ef7a0787b1bded34812862ffe79d711298e5a75b1a77720b19928`. Java 17 must be on PATH, or set `ARTIFACT_PUBLICATION_JAVA` to its executable. `ARTIFACT_PUBLICATION_OUTPUT` optionally retains observations and counterexamples in a chosen directory.

```sh
uv run pytest tests/integration/verify_artifact_publication.py -q -s
```

The required `maintenance-model` CI job runs this command with PostgreSQL and Redis. Missing prerequisites fail; a skipped proof is not success.

Also run the behavioral checks when changing publication or ownership:

```sh
uv run pytest tests/integration/test_agent_guardrail_turns.py tests/integration/test_child_artifact_drafts.py tests/integration/test_rejected_artifact_cleanup.py tests/component/streaming/test_reflection_reject_artifact_orphan.py tests/security/test_streaming_failure_persistence.py -q
uv run python scripts/mutation_gate.py --require-database --id M94-private-candidate-writes-public-artifacts M95-accepted-candidate-never-publishes-artifacts
```

## What is checked

`verification/artifact_publication/ArtifactPublication.tla` covers one root candidate, one artifact, and an independent public reader. It explores root creation and presentation of a child draft revision, acceptance, rejection, Stop while review is pending, and interruption between modeled commits. Streamed XML cannot revise existing artifacts; revisions are seeded through the production service used by `update_artifact`, under a persisted child execution, and presented by the actual chat endpoint. Public reads may happen in any state. The probe runs the actual chat endpoint implementation and PostgreSQL storage for six scenarios per implementation; it emits the observed public states as `ArtifactPublicationPolicy.tla`.

- `UnacceptedStaysPrivate`: public content remains unchanged until acceptance.
- `RejectedPreservesPublished`: rejection or Stop leaves the prior public content and state unchanged.
- `AcceptedPublishes`: a successfully settled accepted candidate makes its artifact retrievable. This positive control rejects an implementation that hides every artifact forever.

The current model has 24 states. `WriteCandidate` summarizes the streamed writes up to the paused judge. `Decide` records the judge result or Stop. `Settle` uses the actual turn's resulting public content, including its production publication transaction. `Interrupt` leaves already committed database state unchanged; it does not simulate killing PostgreSQL.

The bound excludes multiple-artifact atomic publication, arbitrary provider output, browser rendering, and database-server failure recovery. Real PostgreSQL behavioral checks separately cover child references, snapshot/content-hash conflicts after edits, forced-final answers, blocking response guardrails, and cancellation. Do not turn those into model assumptions or delete security or legal tests.

## Historical replay and mutation proof

`historical_scope.py.txt` is the byte-exact `_delegated_scope` function from `ef854f70899919ce6638616bead61885b166be7c:framework/services/artifact_service.py`. The probe binds it at the current authoring-policy seam and runs the real chat again. This restores the historical policy that drafted delegated writes but published root creations immediately; child revision presentation remains a positive control under the current reference-only protocol. The historical source fails privacy after one step and preservation after three; successful acceptance remains a positive control. The original full-source chat regression also failed six of eight observation cases before this change.

Read every model result with `$statechart` when installed. The historical paths are: write an unreviewed report, observe it publicly; and write a report, reject or stop, observe the changed public content after settlement. If the real probe does not reproduce a modeled failure, investigate the model before changing the invariant. Use `$maintain-formal-verification-skill` when changing covered code without having rechecked it.

Both production mutations have been checked against the real-chat tests and against the model runner: reverting `_draft_write_scope` to delegated-only behavior breaks `UnacceptedStaysPrivate`; bypassing `Agent._publish_turn_artifacts` breaks `AcceptedPublishes`. Restore source bytes after each scratch mutation, then rerun the unmodified model and behavioral checks. Never trust a green hand-authored policy table in place of the probe.

## Coverage and synchronization

Last synchronized product commit: `31b5c935465083f5923590a6b06950af34370a6d`, verified on 2026-11-26. The current model passes all 24 states and both historical counterexamples still fail their named invariants. The updated artifact/chat/streaming checks passed 95 behavioral cases; after adapting Stop selection to the active run, the model plus six Stop cases passed again. All four cleanup/publication mutations were caught, and both publication mutations also failed the model. Source bytes were restored before the final pass.

Covered production paths:

- `framework/artifacts/child_drafts.py`: `ArtifactAuthoringScope.writes_drafts` and the bound authoring scope.
- `framework/services/artifact_service.py`: `_draft_write_scope`, draft creation/revision targets, selection and `publish_selected_artifact`.
- `framework/streaming/artifact_middleware.py`: owned draft writes, selected snapshots, public marker IDs, and deferred reference selection.
- `framework/agents/_models.py`: terminal payload/result publication snapshots.
- `framework/agents/agent.py`: private-turn scope, accepted final/tool-preamble/forced-final publication, and rejection cleanup.
- `framework/database/postgresql.py`: existing draft publication and revision compare-and-swap transactions, exercised through the service and the child-artifact tests.

On a covered change, compare the implementation with every modeled transition, run the real probes and historical replay, and confirm the two production mutations still fail. Advance the synchronization commit only after that review; preserve counterexamples as findings rather than weakening invariants.
