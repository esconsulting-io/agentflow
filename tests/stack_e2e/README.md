# Stack E2E

Black-box tests for AgentFlow Core. They talk only HTTP to a disposable stack that `scripts/stack_e2e.sh up` boots
and `scripts/stack_e2e.sh down` throws away. The stack has:

- a fresh tenant database on Postgres with pgvector, running alembic `head` and the system catalog sync;
- LocalStack S3 for tenant object storage;
- the API (`WORKER_MODE=web`) and the worker (`WORKER_MODE=worker`) as separate processes;
- a model provider: scripted (`fake_llm_provider.py` + `fake_llm_scripts.py`), or real OpenAI in the live lane;
- a fake HTTPS internet (`fake_internet.py`, a CONNECT proxy) for websites, MCP servers and OAuth issuers.

The tests never import the application. A missing stack fails the run; it is not skipped.

```bash
scripts/stack_e2e.sh test                                 # boot, run every non-live module, tear down
scripts/stack_e2e.sh test tests/stack_e2e/test_chat.py    # one module
scripts/stack_e2e.sh up    # boot only; then: set -a; source tests/stack_e2e/.stack/env; set +a; uv run pytest ...
scripts/stack_e2e.sh down
```

You need Postgres with pgvector at `E2E_POSTGRES_URL` (a server URL, no database), Redis at `E2E_REDIS_URL`, the
`sugarbun` package (built from the commit in `agentflow_core/sandbox/sugarbun.ref`) and `uv sync --locked`. Logs, JUnit and the env file land in `tests/stack_e2e/.stack/`.

In the scripted lane, only the worker's HTTP server enables the decision inbox and its MCP sign-in.
The regular API keeps the default flags. Both use the same tenant, so a scheduled chat on one replica
can be answered on the other. The fake internet hosts the upstream login and rotates its refresh tokens.
The MCP access token lasts 15 seconds here so the test can observe expiry. Run
`scripts/stack_e2e.sh test tests/stack_e2e/test_decision_inbox.py` for this part of `stack-control`.
To exercise the production default, allow 15 minutes and run
`E2E_INBOX_FULL_TTL=true scripts/stack_e2e.sh test tests/stack_e2e/test_decision_inbox.py -k access_token_expiry --timeout=1100`.

## The lanes and what each one proves

| Lane | When | Provider | Workflow |
|------|------|----------|----------|
| Per PR (Bugspray) | Bugspray's `registered suites` check on every PR, for the suites it selects | Scripted | `stack-e2e.yml` (`workflow_dispatch`, job `stack-e2e`) |
| Release gate | Release cut, before it tags; or by hand | Scripted | `stack-e2e-full.yml` (`workflow_call` / `workflow_dispatch`) |
| Real providers | Nightly at 03:17 UTC, on demand, and on PRs that change the lane | Real OpenAI | `stack-e2e-live.yml` |

**Per PR (Bugspray).** Bugspray is the only per-PR end-to-end gate. Its `registered suites` check plans the suites a
PR needs and dispatches `stack-e2e.yml` on `main` with the PR's candidate and the suite ids it selected. The dispatch
uses the candidate's own runner, suite lists, tests and stack harness, so a PR's new or changed e2e tests run on that
PR. One stack boots from the candidate, and every `stack-*` suite runs against it. The other registered suites run
after that. The result artifact reports each requested suite. A suite passes only with more than 0 tests and 0
skipped, and Bugspray passes the check only when every requested suite passed.

A green `stack-*` suite means the PR's source checkout boots end to end. Migrations apply to an empty database, the
catalog syncs, and the API and worker both come up and enroll the tenant. Every product flow in the suite also behaves
exactly as asserted over HTTP: chat streaming and history, cancellation and approvals, sub-agents, background jobs,
knowledge bases and files, tools, MCP with OAuth, agent config, settings and memory, tenancy and platform admin.
Model output is scripted, so a failure is a Core regression, not model noise. It does **not** prove that a real model
behaves well, or that the packaged wheel works.

**Why PR results show up on main's commits.** GitHub pins a workflow run, and every job check in it, to the commit
the run started on. Bugspray starts these runs on `main`, so each one adds a `stack-e2e` check (and a skipped
`registered suites collect`) to main's latest commit, even though it tested a PR. A busy tip collects dozens, and a
red one means that PR failed its suites, not that main is broken. This is deliberate: the workflow file, harness and
result writer must come from reviewed `main`, and Bugspray only trusts a run that was a `workflow_dispatch` on
`main` at the commit it expects. Moving the runs elsewhere would weaken that. Read the PR's verdict from its
`Bugspray / registered suites` check. To judge main, use `uv run python scripts/main_status.py`: it leaves out runs
titled `Bugspray request <id>` and exits 0 green, 1 red or 2 still running.

`registered suites collect` runs `scripts/run_registered_suite.sh --check` in every PR. It fails if a suite in
`.bugspray/suites.json` has no file selection, if a file no longer collects, or if a module under `tests/e2e` or
`tests/stack_e2e` belongs to no suite. The one module outside Bugspray is `test_live.py`: it needs the `dev` OpenAI
key, and the Bugspray job runs candidate code, which must never see that key.

**Release gate.** It is the same suite, but the stack runs the **built wheel**, installed outside the checkout in its
own venv (`wheel_artifact`). That is how a deployment runs it, so a green run also proves the release artifact
carries everything it needs: migrations, catalog, entry points and dependencies. The tests and harness come from the
same commit. `passes: N` runs the suite N times against one stack. Every pass must be green: there are no retries or
reruns.

The workflow's `web smoke` job opens the `web/` container in a browser against bare Core
([web/tests/stack-smoke](../../web/tests/stack-smoke/README.md)). Core ships without `web/`, so for a caller its failure
is shown but changes neither the result nor the outputs. Run by hand, its failure fails the run. A commit without that
test skips it.

Interface for callers:

```yaml
e2e:
  needs: build
  uses: ./.github/workflows/stack-e2e-full.yml
  with:
    commit: ${{ needs.build.outputs.commit }}               # exact 40-hex SHA
    wheel_artifact: ${{ needs.build.outputs.artifact }}     # optional: one agentflow_backend-*.whl + core-requirements.txt
    # passes: 1
# outputs: passed ('true' only when every test passed in every pass), summary_url (run attempt with the job summary)
```

**Real providers.** `test_live.py` runs against a stack whose API and worker call real OpenAI with the `dev`
environment's key. It uses the cheap tier: `gpt-5.4-mini` plus `text-embedding-3-small`, a few cents a run. It proves
four things that scripted runs cannot:

- a streamed answer, and that the follow-up turn keeps the history;
- a real tool call whose result reaches the answer;
- a real delegation to a sub-agent, which then makes its own tool call;
- knowledge-base retrieval with real embeddings, where a paraphrased query ranks the right document first and chat
  answers from it.

Assertions check exact facts (a token, a product, a time), never wording. The key is scrubbed from logs before
upload. A red nightly is either a provider-contract break (a new API shape, a deprecated model) or a real regression
that the scripted provider hides. Investigate it; do not rerun it away. The lane runs only on PRs that change the
lane itself, never on ordinary PRs.

## Rules

- No retries, reruns or `flaky` markers. Find the cause of a flake and fix it in the test or in Core.
- Every test owns its data: a disposable agent, KB or user, deleted or restored in `finally`. All modules share one
  tenant and one stack, and must pass in any order.
- Assert exact contracts (status, body, ordering), per `.agents/skills/agentflow-test-charter/SKILL.md`.
- A new module must belong to a registered suite (`.bugspray/suites.json` and `scripts/run_registered_suite.sh`), or
  be listed there as owned by its own lane.
