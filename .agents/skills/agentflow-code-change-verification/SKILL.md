---
name: agentflow-code-change-verification
description: Verify AgentFlow changes before handoff, when asked to prepare a PR, and before every push. Run make preflight even for documentation, metadata, or skill changes.
---

# AgentFlow Code Change Verification

## Verification Policy

Run `make preflight` from the repository root before every push, including documentation-only changes.

1. Commit your changes, run `git fetch origin main --tags`, and start with a clean working tree.
2. Use **`make preflight FULL=1`** for the first push of a PR and whenever the change touches migrations,
   database sessions, CI configuration, dependencies, or end-to-end paths. Otherwise, `make preflight` selects
   checks based on the diff against `origin/main`. Both modes test the merged tree.
3. If preflight fails, inspect `.preflight/<check>.log`, fix the cause, commit the fix, and rerun preflight.
   If blocked, report the failure and stop. Never push to let CI check.

Once CI can reuse a passed preflight, skipping it will cost a full CI round.
The Bugspray plugin’s [`preflight-before-push` skill (ES-1100)](https://linear.app/synclyus/issue/ES-1100/add-a-preflight-before-push-skill-to-the-bugspray-plugin-that-runs-the)
will send the receipt automatically. Run preflight independently of the plugin for now.

See [Local PR checks](../../../ci/README.md) for prerequisites and the result format.

## Wrapper profiles

`bash .agents/skills/agentflow-code-change-verification/scripts/run.sh preflight` calls `make preflight`.
Prefix the wrapper command with `FULL=1` for full mode.

Use these other profiles for feedback while editing. None runs the complete CI checks or satisfies the push requirement.

- `quick`: ruff check, ruff format check, pyright, and fast unit tests.
- `full`: lockfile check, ruff check, ruff format check, pyright, Alembic head check, and `scripts/run_ci_tests.sh`.
- `lint`: ruff check and format check only.
- `unit`: fast unit tests only.
- `ci`: repository CI pytest selector only.

## Reporting

In the handoff, report:

- Commands run.
- Pass/fail result.
- Any skipped checks and the concrete reason.
- Any known remaining risk.

## Upstream Influence

- OpenAI Agents Python `code-change-verification`: mandatory verification before completion, clear skip rules, and rerun-after-fix discipline.
- AgentFlow repo rules: repo-local uv, ruff, pyright, Alembic, pytest, and CI conventions documented in `AGENTS.md` and `.cursor/rules/05-testing-and-ops.mdc`.
