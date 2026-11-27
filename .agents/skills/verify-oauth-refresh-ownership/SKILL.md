---
name: verify-oauth-refresh-ownership
description: Verify MCP OAuth refresh ownership across Redis lease expiry and credential persistence. Use when changing refresh locking, refresh transaction boundaries, rotating-token persistence, or terminal OAuth rejection handling.
---

# Verify OAuth refresh ownership

A Redis lease expiring while refresh is running must not permit the same rotating token to be exchanged twice or let a late rejection disable the newly refreshed credential.

## Run

Use the locked Python environment, PostgreSQL with pgvector, Redis, and Java 17. Set `DATABASE_URL` to a disposable PostgreSQL server and `OAUTH_TEST_REDIS_URL` to disposable Redis. `REDIS_URL` is also accepted when present during test collection. Set `OPENAI_API_KEY=dummy-openai-key-for-testing` and `AWS_EC2_METADATA_DISABLED=true`. The test creates its own database and serves a local HTTPS token endpoint with a generated, trusted certificate; no external provider is called.

Download TLC 1.8.0 from `https://github.com/tlaplus/tlaplus/releases/download/v1.8.0/tla2tools.jar` to `/tmp/agentflow-tla2tools-1.8.0.jar`, then run:

```bash
OAUTH_REFRESH_TLC_JAR=/tmp/agentflow-tla2tools-1.8.0.jar uv run pytest tests/integration/verify_oauth_refresh.py -q -s --no-cov
```

The runner verifies SHA-256 `67f9575c3b9ef7a0787b1bded34812862ffe79d711298e5a75b1a77720b19928`. `OAUTH_REFRESH_JAVA` selects Java when needed. `OAUTH_REFRESH_MODEL_OUTPUT` preserves observations, generated `RefreshOwnership.tla`, and separate TLC results for both invariants. Required CI runs this command.

The current implementation must pass both invariants and retain an active fresh credential with one provider call. The historical implementation must make two calls and end with a fresh token marked `needs_reauth`; both invariants must fail. Setup errors, skipped tests, checker failures, and TLS failures do not count as counterexamples.

## Model and implementation

`tests/fixtures/oauth_refresh_ownership.py` exercises actual credential reads/writes and refresh dispatch through separate PostgreSQL sessions, real Redis, and a real local HTTPS server. Only fixture endpoint resolution maps the public stored URL to the local server. TLS verification remains enabled. Existing SSRF and credential validation tests remain intact.

The first refresh is held at the provider. Its real Redis lease is expired, then a second worker arrives. PostgreSQL blocking relationships establish whether it waits. A third transaction holds the credential row so the first worker's persistence blocks after receiving its provider response; the observer checks that the second worker remains blocked through this stage too. A late duplicate request receives `invalid_grant` only after the first worker commits.

Those two observed lock-lifetime facts determine `SerializedThroughCommit` in the model. TLC explores every modeled ordering of the first exchange, lease expiry, second arrival, token response, persistence, and late rejection. The current model reaches 15 states.

- `OneRefreshPerRotation`: at most one exchange consumes the original refresh token.
- `FreshGrantRemainsUsable`: once the first rotation commits, a competing stale rejection cannot disable it.

Bounds: two live workers, one existing user grant, one lease expiry, one successful rotation, and at most one late invalid-grant response. The database connection and its transaction lock remain alive through completion. The model does not prove recovery from database connection loss, process crashes after provider-side rotation, provider token-family revocation policies, multi-grant throughput, or reconnect races. Reconnect, terminal rejection, and transient rejection have separate real database checks in `tests/integration/test_oauth_refresh_ownership.py`.

## Coverage

Last synchronized product commit: `42391e1048bcb2132f204a54a62eb78161e5bdd0`. Rechecked on 2026-11-26 against current integration: 37 OAuth behavioral checks, both model variants with the released checker, and both production mutations.

- `framework/mcp/token_refresh.py::_perform_refresh` owns the PostgreSQL advisory lock keyed by server, scope, and user before the credential re-read.
- `_refresh_session` commits owned transactions, including definitive reauthorization status, and leaves caller-owned transaction completion to the caller.
- `_refresh_credential_after_lock` re-reads, exchanges, and persists through the locked session.
- `McpService.update_credential` and `set_oauth_grant_needs_reauth` retain their reconnect-grant fences.
- `verification/oauth_refresh/historical_refresh.py.txt` is the exact `_perform_refresh` function from `a101daf6a3d362eb48990bc33c557cc447b4339b`.

Read every TLA+ result with pstack `$statechart` when installed. Its report renders both the duplicate exchange and fresh-credential invalidation paths. Follow the installed skill's invocation instructions.

## Prove a change

Temporarily remove the `pg_advisory_xact_lock` statement from `_perform_refresh`. Run the command above: the current implementation must now fail `OneRefreshPerRotation`, with two provider calls and a fresh credential marked `needs_reauth` in its observations. Restore the source exactly and rerun; current and historical variants must both satisfy their expected outcomes.

Run the required behavioral mutations too:

```bash
uv run python scripts/mutation_gate.py --id M103-oauth-refresh-outlives-redis-lease M104-oauth-terminal-rejection-is-durable --require-database
```

M103 removes the PostgreSQL lock. M104 removes the commit that makes a terminal rejection durable. The real database checks must catch both; the unaffected source must pass.

If a counterexample does not replay through the database and HTTPS fixture, treat it as a model discrepancy until explained. Changes to lock lifetime, transaction ownership, grant identity, or persistence semantics require reviewing the observations and transition relation. Keep the two invariants, verify the intended behavior, and prove an actual source mutation still fails before advancing the synchronization record. Use `$maintain-formal-verification-skill` for later changes that have not rechecked this correspondence.
