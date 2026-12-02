# MCP and integration-suggestion implementation

Pre-publication implementation qualification for the two December 1 plans.
Release, consumer adoption and deployment are separate gates; their current status belongs
to the owning pull requests and release workflows. External-client redirect policy is unchanged.

## Source and scope

- Core: `codex/mcp-integration-final`, based on shared alpha
  `7fc5588ed56b7017d2438d8e7b75770b455936c6`.
- SPA: refreshed against main `88b0e0ab2bca71df08dd7a0903bf217ac53ea98c`,
  preserving its authoring and accepted-turn changes.
- TypeScript SDK: `codex/mcp-integration-events`, based on integration branch
  `2fc7e20da220722bd1aa913333f909d2149da8a1`.

The implementation covers MCP security, discovery/review, member connections, Add,
lean/native results, runtime caching, hosted consent/exposure, run leases, SDK 2, and
shared OAuth protocol code. The second plan adds the integration directory, role-aware
cards, durable offers, automatic continuation, preflight and member attention.
Connections-first suggestions retain both installed paths and concrete MCP recovery.

See [review decisions](mcp-integration-review.md), [SDK 2 contracts](mcp-sdk2-contracts.md),
[OAuth core](oauth-client-core.md), [directory](integration-directory.md), and
[run ownership](mcp-agent-run-lifecycle.md) for implementation boundaries and rollback.

## Verification

- Core lock, Ruff and formatting pass. Full Pyright: zero errors; 1,026 unchanged warnings under
  the repository's existing basic-mode warning policy. The stricter extension, streaming
  and tool contract check also passes with zero errors or warnings.
- Unit/component CI selector: all 14,660 cases qualified using retained passes and
  affected replays. The initial vocabulary assertion and injected-logger teardown
  were corrected; their eight- and 29-case modules pass, and both original cases
  also pass through the CI selector.
- Database/security CI selector: all 4,792 cases qualified. The original 4,790-case
  universe ran using retained passes and four existing CI shards. After correcting stale
  fixtures and strengthening security coverage, 4,774 unchanged passes are retained and
  the final affected CI-selector replay passes all 18 cases, including two added modes.
  One original approval case exceeded its unchanged 30-second subprocess deadline. Its
  exact case, neighboring sequence and final CI replay pass unchanged; no child output
  survived the original cancellation, so startup versus execution cause is unverified.
- Protected security ownership passes. Retired credential-scope records are documented
  separately from preserved admission, exact-grant and refresh-ownership promises.
  Refresh-lock, inventory-CAS, disabled-server admission, schema leakage, unattended
  goal and exact-grant mutations are caught, and restored cases pass. The refresh current/counterexample checks also pass with real TLC.
- SPA final review: 15 affected suites pass all 269 cases. Typecheck passes against
  the unchanged baseline (920 existing errors, 87 fewer across 31 files). Changed source
  lint and formatting pass. The earlier production build passed with a 6 GB Node heap;
  final SDK-pin build and hosted checks are recorded in the SPA PR.
- TypeScript SDK event release qualification: full `pnpm run ci` passed 1,031 tests,
  contract checks, SDK/CLI builds and package dry run with Node 24.22.1 and pnpm 10.32.1.
  The follow-up exact-Core contract snapshot, MCP DTO/OAuth corrections and real HTTP
  buffered/streamed event checks are qualified in the SDK PR before SPA adoption.
- Genuine installed MCP 1.30 interoperability passes against the SDK 2 client:
  discovery rejection, legacy initialize, one echo call, resources list/read, no hidden
  relist. See [qualification](mcp-legacy-interoperability-qualification.md).
- The unpublished Core wheel passes installed-runtime application, migration,
  template, logging, sandbox and CLI checks using its documented `brand` extra.
  New runtime modules, the integration prompt and migration 0444 match source bytes.
- Real-model Add and ordinary-member OAuth Connect journeys pass through durable
  completion, outbox processing, a fresh agent, actual SDK tool execution and the
  correct document answer. OAuth/MCP servers are synthetic HTTP fixtures; model calls
  are real. See [qualification](integration-live-qualification.md).
- Browser inspection covers real Vue card components: Connect, request access, retry,
  permission disclosure/account label, connecting and read-only states. Connected Apps
  pagination was also inspected through entry 101 after an earlier revoke; its HTTP-boundary
  regression covers revoke plus first-page/later-page failures and retries (five affected
  component/page tests pass). Live vendor
  OAuth applications and production deployment are not qualified by these checks.

Core verification uses Python 3.11.15, uv 0.13.4, PostgreSQL 16.11 with vector, private
Redis, pinned Pyodide assets and Deno 2.8.3. Test databases and services are disposable;
no tenant database is reset or stamped. Task-owned PostgreSQL and Redis services are isolated from existing local services;
source worktrees and local evidence remain.

## Final critical review

The review additionally exercised synchronized OAuth configuration changes, connection
pool eviction deadlines, import/execution lock ordering, atomic metadata audits, raw
resource persistence and native model projection, immediate credential/assignment cache
revocation, and durable card states after reload or delayed OAuth projection. Fixes keep
authorization-code provider HTTP outside the consumed-claim transaction, fence grant
commits against current server settings,
and batch owned request states in a bounded POST body. Negative mutations demonstrated
that the affected security and persistence regressions are caught. Final review also fixes
lease-overrunning refresh batches, per-server credential reads, cached UI metadata leakage,
and truncation selectors that differed from stored MCP paths. Regression checks follow the
actual advertised selectors through paging, execution, persistence and replay; they retain
native images, complete binary paths and schema-declared business metadata.

The final composed regression qualification covers all 460 selected cases: 457 unchanged
passes are retained, and the three old projection-shape assertions were aligned with
canonical paths and passed in the complete 22-case resource replay. Two paid-model cases
are intentionally deselected. The 99-case cached-result/serialization gate and 19-case
post-mutation replay pass; restored worker, UI-metadata and advertised-path counterexamples
fail at their intended boundaries. Full static checks and exact-source SDK schema generation
precede publication. SPA review also verifies
normalized HTTP errors, failed-load retry, multi-server import controls, and parent-owned
batched refresh across chat and preflight surfaces.

## Adoption

Publish and adopt the SDK event contract through its integration release process.
Ship the dual-shape SPA before Core. Migration 0439 contracts the schema, so old Core
workers must be drained before adoption. Migrations 0438 and 0440–0444 preserve their
documented credential, consent, assignment, request and lease data.

The separate SPA post-Core worktree and `review-artifacts/mcp-post-core-cleanup.patch`
remove the legacy card/parser/manual Continue after Core adoption; its chat tests pass.
The Settings availability endpoint remains in use.

Deferred loading remains postponed, including measurement. New MCP Prompts, Elicitation,
Tasks and Apps are excluded. Resource subscriptions have no specified consumer. The
optional registry-aggregator proposal job remains unimplemented pending a chosen trusted
feed and curation workflow. Shared OAuth state tables remain separate to preserve active
flow formats, encryption bindings and transaction fences; shared protocol code is unified.
