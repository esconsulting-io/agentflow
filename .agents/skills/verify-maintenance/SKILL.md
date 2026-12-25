---
name: verify-maintenance
description: Verify AgentFlow maintenance claims after changes to claim acquisition, frozen reviews, provider dispatch, application evidence, completion, rejection, or recovery. Run the bounded TLA+ model with production Python policy and the real PostgreSQL lifecycle tests.
---

# Verify maintenance claims

A completed maintenance cursor requires a committed effect or validated no-op. Advancing it from provider settlement loses unfinished memory or Wiki work. A rejected memory response must release its claim with backoff so one malformed answer cannot disable future reviews forever.

## Run the checks

Use Java 17 and the repository's locked Python environment. Download the checker pinned in `verification/tlc.json` once:

```sh
curl --fail --location "$(jq -r .url verification/tlc.json)" --output /tmp/agentflow-tla2tools.jar
uv run python scripts/verify_maintenance_model.py --jar /tmp/agentflow-tla2tools.jar --check-replays --output /tmp/agentflow-maintenance-verification
```

The runner checks the JAR against the pinned `sha256` before execution. Use `--java` when Java is outside PATH.
The current model must pass. The aggregate CI `test` job also requires the model job to succeed. The two historical replays must fail their named invariants; syntax errors and unrelated failures do not count.
Use `$statechart` when installed to read each result. Give it the generated model, configuration, and policy from the output directory. Do not copy that skill's launcher commands into this skill.

Run the database refinement checks against a disposable PostgreSQL server with pgvector:

```sh
DATABASE_URL="$MAINTENANCE_TEST_DATABASE_URL" uv run pytest tests/integration/test_maintenance_progress.py tests/integration/test_maintenance_claim_reconciliation.py --no-cov -q
DATABASE_URL="$MAINTENANCE_TEST_DATABASE_URL" uv run python scripts/mutation_gate.py --id M63-maintenance-completion-requires-application --require-database
```

Set `MAINTENANCE_TEST_DATABASE_URL` to the disposable server's PostgreSQL URL. The pytest fixtures create and remove their own databases. These tests exercise the worker flow, real memory and Wiki effects, crashes, source changes, and transaction fences. They simulate provider responses and do not make paid calls. They are integration tests, not deployed-service e2e coverage.

## Coverage and synchronization

Last confirmed product commit: `7e62f9ddf`.

| Model action | Product boundary |
|---|---|
| Claim | `agentflow_core/memory/maintenance_progress.py::claim_maintenance` token-fenced UPDATE |
| Freeze | `prepare_maintenance` commits the frozen interval and digest |
| Dispatch, SettleProvider | `agentflow_core/memory/sleep_time.py::_run_maintenance_operation` and `_run_sleep_time_creation` provider boundary |
| ApplyOrValidateNoOp | `record_maintenance_application_in_session` shares the effect transaction; `record_maintenance_application` records validated no-ops |
| Finish | `finish_maintenance` checks token, cursor, source, scope and application outcome in PostgreSQL |
| RejectResponse | `agentflow_core/memory/sleep_time.py::_settle_review` releases rejected reviews |
| ReconcileComplete, ReconcileRelease | `classify_parked_claim`, `reconcile_maintenance_claims`, `release_undispatched_claims` |
| Crash | Coroutine loss between these committed operations |

The runner derives recovery decisions from the actual `classify_parked_claim` function. It executes the actual `_settle_review` for all four rejected outcomes, recording commands at the database boundary. The model does not replace PostgreSQL verification of those commands.

Before changing a covered boundary, compare it with this commit. Move the synchronization commit forward only after checking the model's atomic steps against the new transactions and rerunning both verification layers. Use `$maintain-formal-verification-skill` when available for this review.

## Bounds and assumptions

TLC explores two workers, one conversation, one operation selected from memory and Wiki, nine possible claim generations, and the production failure limit of eight. Successful effects and validated no-ops share one atomic handled state. A crash may occur between steps. Each application marker commits with its effect. Token generations abstract unique UUIDs. The model permits reconciliation while an owner is still running.

Backoff is abstracted as permission to attempt the next claim. The database tests prove the actual deadline. Source edits, scope changes, provider retry siblings, multiple conversations, cancellation wiring and SQL isolation are outside the model and retain their existing tests. This is bounded safety checking, not an unbounded proof or a liveness proof.

## Historical counterexamples

- [PR #1458 review](https://github.com/esconsulting-io/agentflow/pull/1458#discussion_r3969524576). `verification/maintenance/settlement_without_application.py` preserves the classifier from commit `6593390d4c890ee09a51f2e1d2c62d168d225f89`, with comments and annotations simplified. Claim, freeze, dispatch, provider settlement, then reconciliation advances without application. `CompletionHasApplication` fails.
- [PR #2417](https://github.com/esconsulting-io/agentflow/pull/2417). Claim, freeze, dispatch, provider response, then rejection retains the claim. `RejectedResponsesRelease` fails. The replay changes this transition only; the current policy is derived from the real settlement function.

For source-mutation proof in a scratch checkout, make the classifier return `complete_applied` whenever `evidence.settled` is nonzero, then run the current model without replay flags. It must fail `CompletionHasApplication`. Restore it. Next, replace the rejected branch of `_settle_review` with a return that does not call `finish_maintenance`. It must fail `RejectedResponsesRelease`. Restore it and require the current model to pass.

When a check fails, read the shortest trace before editing the model. Replay the actions through the database tests. Fix a modeling error only when the real code disproves the trace. Do not weaken an invariant to accommodate a regression.
