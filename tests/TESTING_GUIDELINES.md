# Testing Guidelines

This file is intentionally short; operational commands and placement rules live
in `tests/README.md`.

Good AgentFlow tests prove behavior:

- Exercise real contracts, workflows, state transitions, permission boundaries,
  streaming events, or persistence rules.
- Use realistic data and clean it up.
- Fail clearly when setup is missing instead of silently skipping a configured
  environment.
- Keep mocks at the unit/component boundary; use real services for integration
  and system gates when the behavior depends on those services.

Low-value tests to avoid:

- Status-code-only endpoint pings.
- Hard-coded fake IDs that make `404` an acceptable result.
- Assertions that accept any JSON object/list.
- Broad monkeypatches that bypass the behavior the test claims to cover.
- Generated result files, bytecode, or cache artifacts committed to git.

Before merging a new test, ask: would this fail for a bug users or operators
would care about? If not, tighten the assertion or delete the test.
