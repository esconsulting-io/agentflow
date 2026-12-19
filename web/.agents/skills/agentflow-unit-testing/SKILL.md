---
name: agentflow-unit-testing
description: Apply project-specific unit test practices when adding or reviewing unit tests for the standalone AgentFlow Vue app.
---

# AgentFlow Unit Testing

Use this skill for focused unit tests of app-owned logic. It supplements the project workflow requirement for one automated end-to-end test per workflow; a unit test never satisfies that requirement.

## Choose a useful unit boundary

- Read the current package scripts, nearby tests, and implementation before choosing a runner or pattern. The repository uses Node’s built-in test runner for `tests/*.test.ts`. Playwright now provides local browser checks through `pnpm test:browser` and a separate connected runner through `pnpm test:e2e`; no Vue component-test runner is configured.
- Unit-test logic owned by this app: input validation, scope/context selection, mapping, state transitions, error handling, and SDK adapter behavior.
- Keep the unit under test real. Replace only external boundaries such as Auth0, network transport, clocks, or the SDK client when they are not the behavior being tested.
- Name the concrete observable failure each test would catch. Assert returned values, user-visible state, emitted public events, request contracts, or persisted/reloaded state as appropriate.

## Cover behavior without creating test clutter

- Cover the normal path and meaningful boundaries: invalid input, permission rejection, failed request/retry, cancellation, stale data, or recovery when those branches exist.
- For persistence adapters, make writes affect later reads and return independent values where the real contract does. For async state, control completion order with deferred promises or the runner’s timer tools instead of arbitrary sleeps.
- Avoid tests that only assert a component exists, repeat supplied props, snapshot large objects, inspect source strings, or depend on incidental call counts and generated identifiers.
- Do not multiply independent options into a Cartesian product. Add combinations only when one choice changes another choice’s availability, validation, request, or visible result.
- Strengthen an existing test when it already protects the same contract. Do not add a test framework or dependency without a demonstrated gap and a project decision.

## Verify and report

- Run the narrowest relevant test first, then the repository’s required test command for an implementation change. Confirm that tests actually ran and report the behavior protected and any unverified branches.
- Keep claims within the unit’s boundary. A mocked SDK response proves the app’s handling of that response; it does not prove real authentication, backend authorization, hierarchy isolation, or persistence.
- Every workflow still needs an automated browser end-to-end test through the real app and the approved non-production Auth0/AgentFlow environment. Track that test separately in `PROJECT_PLAN.md`.
- Local browser tests may replace runtime/network boundaries with explicit fixtures. Never record those as connected E2E passes. Connected Auth0 execution requires an approved environment and explicit authorization; keep traces, screenshots, video, credentials, tokens, and authenticated browser state out of connected-test artifacts.
