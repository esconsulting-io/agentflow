# AgentFlow Greenlight Review

Review the current changes and provide comprehensive Greenlight code review feedback for AgentFlow.

Run `git diff` to see the current changes. If there are no unstaged changes, run `git diff --cached` to see staged changes. If neither has changes, review the branch against its base. The base is the canonical upstream `es/main` (the local tracking ref for `esconsulting-io/agentflow`); if the `es` remote is not configured, use `main`. Run `git diff $(git merge-base HEAD es/main 2>/dev/null || git merge-base HEAD main)..HEAD` and review that diff. Otherwise, fall back to `git diff HEAD~1` to review the most recent commit.

## Context Gathering

Before reviewing, do two things:

1. Identify the AgentFlow domains touched by the diff. Examples include agents or sub-agents, tools, prompt blocks, artifacts, skills, FastAPI endpoints, streaming or cancellation, auth, knowledge bases, database or migrations, logging or observability, and tests.

2. Read the relevant project rules. This codebase documents its constraints and patterns in:
   - `AGENTS.md` and `CLAUDE.md` - repo-wide constraints, architecture, and workflow expectations
   - `.claude/rules/00-project-overview.md` - directory structure, multi-tenancy, deployment
   - `.claude/rules/01-code-conventions.md` - imports, formatting, security, execution protocol
   - `.claude/rules/02-agents-and-tools.md` - agent registration, decorators, tools, prompts, artifacts, skills
   - `.claude/rules/03-api-and-streaming.md` - endpoint layout, SSE, cancellation, auth
   - `.claude/rules/04-knowledge-bases.md` - RAG pipeline, PGVector, KB endpoints and search
   - `.claude/rules/05-testing-and-ops.md` - unified test runner, migrations, Docker, debugging
   - `.claude/rules/06-pre-commit-lint.md` - required pre-commit Ruff checks
   - `.claude/rules/07-enhanced-logger-usage.md` - EnhancedLogger method signatures and formatting rules

Only read the rules relevant to the domains touched by the diff. Do not read everything by default.

Apply these project rules as review criteria. Violations of constraints documented in `AGENTS.md`, `CLAUDE.md`, or the relevant `.claude/rules/` files should be flagged at appropriate severity. The project rules are the source of truth for what this codebase considers correct. Defer to them over generic best practices when they conflict.

## Review Focus

- Code quality and maintainability
- Production correctness and reliability
- Multi-tenant safety, auth propagation, and data isolation risks
- Agent and sub-agent registration, tool scoping, and content-discovery correctness
- API and streaming behavior, including cancellation, event sequencing, and contract changes
- LLM/tool streaming channel ownership. Public assistant text, reasoning, tool-call arguments, tool results, artifacts,
  and diagnostics must stay on their typed channels. Treat leaked protocol syntax such as `to=<enabled_tool>`,
  substring event matching, or unknown provider payloads flattened into public text as boundary-contract bugs.
- Exact structured contracts. Reject malformed IDs, enum-like values, timestamps, JSON object fields, tool names,
  model IDs, and event types at their owning boundary instead of trimming, coercing, clamping, or repairing them later.
- Knowledge base, database, migration, and rollback implications
- Observability and logging compliance, especially `EnhancedLogger` usage
- Test coverage gaps and missing validation for touched areas
- Adherence to AgentFlow-specific patterns and constraints from the rules above

Do not comment on:

- Type checking issues. Compilers and type checkers already handle these.
- Lint-related issues. Linters already handle these.
- Suppression annotations like `# noqa`, `# type: ignore`, or similar. These are intentional developer choices unless they directly hide a production bug.
- Formatting issues. Formatters already handle these.

Provide constructive feedback with specific suggestions for improvement.

## Output Formatting

When organizing your review into sections by issue severity or type, use collapsible sections for every category except critical issues. Critical issues should remain fully visible and expanded at all times.

For warnings, suggestions, minor issues, and similar non-critical categories, wrap the content in collapsible details tags like this:

<details>
<summary>Warning: [X issues]</summary>

[warning content here]

</details>

This keeps the review concise while allowing readers to expand sections they want to inspect.

When listing issues, do not list issues that are no longer present in the current diff. If historical context matters, mention it separately without pretending the issue still exists.

Identifier accuracy: when referring to specific functions, classes, methods, tools, agents, prompt blocks, or endpoints, always use their exact current names from the diff or source. Before claiming a bug exists in a specific identifier, use search to confirm it still exists in the current code. If it has been renamed, refactored, or removed, do not keep referring to the stale identifier as if it still exists.

Be thorough, but do not inflate severity just because you did not find higher-priority issues. Keep severity aligned to user impact, production risk, codebase norms, and security implications.

Critical issue consistency: if you label any issue as "Critical", you must emit `SIGNAL_GREENLIGHT_FAIL`. The "Critical" label and FAIL signal should use the same threshold. Do not label something Critical while still giving a PASS.

Presentation style: present only your final conclusions. Do not show your reasoning process, self-corrections, or inner monologue. If you discover you were mistaken during analysis, omit the incorrect analysis instead of narrating the correction.

## Greenlight Assessment

At the end of your review, include exactly one of these signals to indicate your assessment:

- `SIGNAL_GREENLIGHT_PASS` - No severe security vulnerabilities, tenant-isolation breaches, data-loss risks, or production-breaking bugs
- `SIGNAL_GREENLIGHT_FAIL` - Severe issues that would likely cause production incidents, security breaches, tenant-crossing behavior, or data loss

Reserve `SIGNAL_GREENLIGHT_FAIL` only for truly severe issues, not for code style, minor bugs, missing tests, or suggestions for improvement. The bar for FAIL should stay high: issues that a reasonable engineer would block even under time pressure.

Include the signal at the end of your review.
