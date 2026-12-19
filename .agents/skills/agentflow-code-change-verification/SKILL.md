---
name: agentflow-code-change-verification
description: Verify AgentFlow changes before handoff, PR preparation, and every PR push. Use for verification requests, focused local checks, and preflight.
---

# AgentFlow Code Change Verification

## Verification policy

Before **every PR push**, including the first, run the [pre-commit lint](../../../.cursor/rules/06-pre-commit-lint.mdc)
and `make test-changed`, which runs the unit and integration tests your changes affect. If a test fails, fix the cause
and rerun until it passes. If blocked, report the failing test and leave the branch unpushed.

`make test-changed` stops after 2 minutes of tests. When that leaves some out, its last line starts with `INCOMPLETE`
and says how many. Such a run is enough to push if nothing failed. Report it as incomplete, never as "all tests pass".

Then push and let hosted CI run every check, including the tests left out. It takes a few minutes, less than a local
preflight. Watch the checks on the latest commit and fix what your change broke. They must be green before a merge.

`make preflight` is optional. Use it to reproduce a CI failure or to check without pushing.

When receipt reuse is enabled, CI accepts a passing Bugspray preflight receipt and skips the covered fast checks
while the test and mutation jobs still run on hosted CI.
With the repository opted in via [`.bugspray/preflight.json`](../../../.bugspray/preflight.json), the installed
and signed-in Bugspray plugin sends the receipt automatically through `preflight-before-push`.

## Local profiles

Run the wrapper from the repository root. The `preflight` profile calls `make preflight` directly.

```bash
bash .agents/skills/agentflow-code-change-verification/scripts/run.sh preflight
```

Use `scripts/run.sh quick` (the default) for fast feedback while editing. It runs Ruff lint and format checks,
Pyright and unit tests. It is not full CI. None of the following helpers or `quick` replaces `make test-changed`.

- `lint` checks Ruff lint and formatting.
- `unit` runs fast unit tests.
- `ci` runs only the repository CI pytest selector.
- `full` adds lockfile, Ruff, Pyright and Alembic head checks to that pytest selector.

For a handoff without a push, choose checks appropriate to the change. Validate touched files for docs,
metadata or skill text edits. See [Testing & Operations](../../../.cursor/rules/05-testing-and-ops.mdc)
for targeted tests and migration checks.

Report commands and results, reasons for skipped checks, and any remaining risk.
