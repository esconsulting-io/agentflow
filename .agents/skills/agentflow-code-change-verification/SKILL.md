---
name: agentflow-code-change-verification
description: Run AgentFlow verification before handoff or PR after code, test, schema, migration, prompt, tool, agent, build, or API-contract changes. Use for explicit verify/validate/PR-ready requests; downscope for docs-only, metadata-only, or skill-text-only edits unless runtime checks are requested.
---

# AgentFlow Code Change Verification

## Overview

Use this skill before marking AgentFlow code changes complete. It is a thin wrapper around the repo's verification expectations, not a replacement for `AGENTS.md` or `.cursor/rules/05-testing-and-ops.mdc`.

## When To Use

- The user asks to verify, validate, prepare a PR, or finish AgentFlow code changes.
- Changes touch Python runtime behavior, tests, schemas, migrations, prompts, tools, agents, build/test configuration, dependencies, or API contracts.
- A handoff would otherwise rely on unverified assumptions about lint, typing, tests, migrations, or CI selectors.

## Downscope For

- Docs-only, metadata-only, or skill-text-only edits. Validate the touched files and report why runtime checks were skipped.
- Pure comments, planning notes, or research with no repository changes.
- Tiny focused changes where a narrower command gives better signal than a full profile. Report the narrower command and the reason.

## Quick Start

Run the wrapper from the repository root:

```bash
bash .agents/skills/agentflow-code-change-verification/scripts/run.sh quick
```

Profiles:

- `quick`: ruff check, ruff format check, pyright, and fast unit tests.
- `full`: lockfile check, ruff check, ruff format check, pyright, Alembic head check, and `scripts/run_ci_tests.sh`.
- `lint`: ruff check and format check only.
- `unit`: fast unit tests only.
- `ci`: repository CI pytest selector only.

## Verification Policy

- Treat `AGENTS.md`, `.cursor/rules/05-testing-and-ops.mdc`, and nearby repo patterns as the source of truth.
- Run `quick` for PR-ready runtime changes unless a narrower check is clearly more appropriate.
- Run `full` when touching migrations, DB connection/session behavior, CI/build config, dependencies, or release-sensitive paths.
- If a check fails, fix the issue or explain the blocker, then rerun the relevant check. The wrapper itself does not apply fixes.

## Reporting

In the handoff, report:

- Commands run.
- Pass/fail result.
- Any skipped checks and the concrete reason.
- Any known remaining risk.

## Upstream Influence

- OpenAI Agents Python `code-change-verification`: mandatory verification before completion, clear skip rules, and rerun-after-fix discipline.
- AgentFlow repo rules: repo-local uv, ruff, pyright, Alembic, pytest, and CI conventions documented in `AGENTS.md` and `.cursor/rules/05-testing-and-ops.mdc`.
