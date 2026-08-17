---
name: agentflow-test-charter
description: Govern test decisions in AgentFlow. Use whenever adding, changing, reviewing, auditing, consolidating, or deleting tests; fixing a bug that may need regression coverage; or deciding whether existing coverage is useful. Enforce unique regression value, exact observable contracts, one authoritative test layer, deterministic state, deletion-first consolidation, and negative-mutation proof. Do not add tests for CI workflows, skills, instructions, or policy text.
---

# AgentFlow Test Charter

## Mission

Maximize meaningful production regressions detected per test maintained.

A test earns its place only when it protects a named behavior that matters to users, operators, security, data
integrity, or a supported extension contract. Test count, line coverage, execution activity, and duplicated confidence
are not goals.

## Name the failure first

Before writing or preserving a test, complete this sentence:

> This test fails when [specific externally observable production behavior] is broken.

If the failure cannot be stated precisely, do not add the test. Rewrite or delete an existing test that cannot
justify itself this way.

Do not infer that a test is useful merely because it executes production code, passes in CI, or once caught a bug.

## Decide before editing

Inspect the implementation and search every test layer for the behavior, public symbol, route, error, and persisted
effect. Then choose exactly one disposition:

- **Keep**: an existing test uniquely proves the exact contract.
- **Strengthen**: the right test exists but permits broken behavior.
- **Consolidate**: multiple tests protect the same failure; retain the clearest authoritative test.
- **Delete**: the test protects no meaningful or unique behavior.
- **Add**: no existing test can detect the named regression.

Prefer strengthening, consolidating, or deleting before adding.

## Assert the exact contract

Assert the narrowest correct observable result:

- Exact HTTP status.
- Exact structured success or error discriminator.
- Relevant response identity or payload fields.
- Required persisted side effects.
- Required absence of forbidden side effects.
- Exact exception type and stable contract message when the exception is public behavior.

Reject `status_code < 500`, `status_code != 500`, broad status sets, `assert True`, `len(value) >= 0`, generic
truthiness, and incidental non-null checks when a more specific contract exists.

Allow multiple outcomes only when the supported production contract intentionally permits every outcome and the
test explains the reason. Do not encode implementation uncertainty as flexibility.

A no-exception assertion is valid only when acceptance itself is the exact contract and nearby coverage proves the
corresponding rejection boundary.

## Test behavior, not implementation

Prefer externally observable behavior over:

- Source inspection or file-content assertions.
- Function, class, decorator, or constant existence.
- Restating production mappings in test-owned mappings.
- Verifying values returned by mocks without exercising owned behavior.
- Internal call order without a production consequence.
- Framework or library behavior already owned upstream.
- CI workflow structure or mechanics.
- Documentation, skills, agent instructions, or repository policy text.

Do not add tests for this skill. Review and validate skill text directly.

Mock only at a real ownership boundary. Do not mock the behavior being proved. Prefer a small real collaborator when
mocking would make the assertion self-fulfilling.

## Give each contract one authoritative layer

Choose the cheapest layer that crosses every boundary required to prove the behavior:

- **Unit**: pure logic, validation, transformations, and local state.
- **Component**: collaboration among several real in-process modules.
- **Integration**: database, Redis, persistence, migrations, or provider adapters.
- **API**: authentication, authorization, validation, and request/response wire contracts.
- **E2E**: boot viability and a small number of critical user journeys.

A higher-layer test must detect a distinct integration failure. Do not repeat a lower-layer assertion merely for
confidence. Do not keep both tests because their fixtures or filenames differ.

## Own all required state

Blocking tests must create and clean up their required agents, rows, assignments, models, and configuration.

Do not:

- Select an arbitrary existing tenant row.
- Depend on shared mutable tenant contents.
- Skip because required application state is missing.
- Depend on suite order.
- Depend on wall-clock timing when explicit synchronization is possible.
- Turn an application bootstrap failure into an optional prerequisite.

External infrastructure may follow the repository's established CI provisioning policy. Missing application state
is a fixture defect or a hard failure, not a reason to skip.

## Prove the test can fail

For every meaningful new or strengthened test, identify the smallest plausible production mutation that breaks the
claimed contract.

When focused local execution is authorized:

1. Apply the mutation temporarily.
2. Run only the authoritative test.
3. Confirm failure for the intended reason.
4. Restore the production code.
5. Confirm the focused test passes.

Never leave a mutation in the worktree. Do not run the full CI suite locally when the user requires hosted-CI
verification.

When mutation execution is unavailable or outside scope, report the exact proposed mutation. Do not claim mutation
proof was executed.

## Delete aggressively but preserve real boundaries

Delete or consolidate a test when:

- Another test detects the same production failure.
- It only confirms mocks, constants, fixtures, or upstream framework behavior.
- It tests CI workflow mechanics, documentation, skills, or policy wording.
- It permits broken behavior through broad assertions.
- It depends on mutable ambient state.
- It would continue passing after the claimed behavior was removed.
- Its only value is increasing test count or coverage.

Preserve distinct boundary, persistence, concurrency, authorization, rollback, cancellation, and failure-path
contracts even when their setup looks similar.

## Review adversarially

For every test under review, answer:

1. What exact production defect does this catch?
2. Can the implementation be materially wrong while this still passes?
3. Is another test already authoritative for the same defect?
4. Does the assertion prove more than the setup establishes?
5. Does the test own all application state it consumes?
6. Would a harmless internal refactor break it?
7. Would the named harmful mutation break it?

Treat an unexplained answer as a reason to rewrite or delete the test.

## Respect the task boundary

For audit-only work, do not edit files, run tests, commit, push, or open pull requests.

For implementation work, preserve unrelated changes, follow repository-native verification, and keep local versus
hosted-CI evidence separate. If the user requires remote-only CI, do not run CI locally.

## Handoff with evidence

Report:

- Contracts added, strengthened, or removed.
- Tests deleted or consolidated.
- The unique regression each retained test detects.
- Negative mutations executed or proposed.
- Verification actually performed.
- Hosted CI state separately from local verification.

Never describe a suite as high signal merely because it is green.
