---
name: agentflow-code-change-verification
description: Verify AgentFlow changes before handoff, PR preparation, and every PR push. Use for verification requests, focused local checks, and fast preflight.
---

# AgentFlow Code Change Verification

## Verification policy

Before **every PR push**, including the first, commit the changes and run `make preflight` from a clean repository
root. The fast checks target a runtime under five minutes. If preflight fails, fix the cause, commit any fixes and
rerun until it passes. Never push to let CI check. If blocked, report the failing check and leave the branch unpushed.

When receipt reuse is enabled, CI accepts a passing Bugspray preflight receipt and skips the covered fast checks
while full integration and mutation jobs continue on 30-core hosted CI.
With the repository opted in via [`.bugspray/preflight.json`](../../../.bugspray/preflight.json), the installed
and signed-in Bugspray plugin sends the receipt automatically through `preflight-before-push`.

## Local profiles

Run the wrapper from the repository root. The `preflight` profile calls `make preflight` directly.

```bash
bash .agents/skills/agentflow-code-change-verification/scripts/run.sh preflight
```

Use `scripts/run.sh quick` (the default) for fast feedback while editing. It runs Ruff lint and format checks,
Pyright and unit tests. It is not full CI. None of the following helpers or `quick` replaces preflight.

- `lint` checks Ruff lint and formatting.
- `unit` runs fast unit tests.
- `ci` runs only the repository CI pytest selector.
- `full` adds lockfile, Ruff, Pyright and Alembic head checks to that pytest selector.

For a handoff without a push, choose checks appropriate to the change. Validate touched files for docs,
metadata or skill text edits. See [Testing & Operations](../../../.cursor/rules/05-testing-and-ops.mdc)
for targeted tests and migration checks.

Report commands and results, reasons for skipped checks, and any remaining risk.
