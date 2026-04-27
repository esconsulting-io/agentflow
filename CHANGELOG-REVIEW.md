# Review Changelog

Fresh review started: 2026-04-25

## Current Status

Phase 1 through Phase 3 review work is complete. Phase 4 approved remediation scope and follow-up review hardening are implemented and verified locally.

The work intentionally focused on production-readiness risks and small structural slices. Broad large-file splitting and nonessential cleanup were left alone.

## Changes Made In This Review Pass

### Phase 4 Tooling Alignment

- Installed/selected `uv` 0.11.7 locally via the active PATH.
- Updated `pyproject.toml` to require `uv==0.11.7`.
- Updated `Dockerfile` and README references to use `uv` 0.11.7.
- Verified `uv run --no-sync python -V` and `uv lock --check`.

### Phase 4 Durable Assistant Streaming State

- Added migration `0033_assistant_message_stream_states.py` for assistant message states: `streaming`, `failed_partial`, and `cancelled_partial`.
- Updated database model comments/constraints to recognize the new assistant stream states.
- Added `ExecutionService.begin_assistant_message_state()` and `ExecutionService.checkpoint_assistant_message_state()`.
- Updated root-agent visible assistant streaming to create a durable row on first visible delta, checkpoint partial content, complete without duplicate assistant text, and mark partial failure/cancellation states.
- Made durable stream part IDs unique per visible segment so pre-tool and final text in one turn cannot collide.
- Kept no-token terminal failures on the generic assistant fallback path instead of writing empty partial rows.
- Centralized assistant turn completion/fallback logic so missing durable rows fall back to normal assistant persistence.
- Skipped generic root error/cancel text rows when a durable assistant message state already exists.
- Updated timeline handling so partial assistant stream states are visible in response metadata and `cancelled_partial` behaves as a cancelled root response.
- Added focused durable-streaming and execution-service tests.

### Phase 4 Localized API/Ownership/SSE Fast Fixes

- Added fail-closed owner checks to batch status/output reads, sharing the cancel endpoint's hidden-404 behavior.
- Updated universal attachment upload to verify optional `conversation_id` access for the authenticated user, not just conversation existence.
- Fixed `GET /settings` to return `auth0_user_id` and `tenant_name` fields matching `SettingsResponse`.
- Moved `/llm/chat` SSE capacity acquisition before provider stream creation and release capacity if stream setup fails.
- Updated LLM config model-preference writes to use a tenant-scoped service method instead of mutating detached ORM rows.
- Added focused endpoint tests for batch ownership, attachment conversation ownership, settings response identity fields, and LLM SSE capacity gating.

### Phase 4 Scheduler And Background Work

- Added a compatibility async session helper over the current tenant DB session factory.
- Updated scheduled-job claiming to use row-level locking with `FOR UPDATE SKIP LOCKED`.
- Keyed scheduled-job executions by the claimed scheduled occurrence instead of the current wall-clock minute.
- Scoped scheduled-job polling under `tenant_context(tenant_id)` so handlers inherit the same tenant as DB work.
- Preserved and documented advance-before-handler behavior.
- Added scheduled-job worker tests.

### Phase 4 Tenant Hardening

- Removed the highest-risk tenant DB handle pinning from `SettingsService`; it resolves the tenant DB per call.
- Made `SettingsService` reads, updates, and resets fail closed when called without an active tenant context.
- Made `tenant_context()` nested-safe by restoring the previous ContextVar token.
- Replaced direct tenant mutation in attachment ingestion with scoped tenant context usage.
- Used explicit tenant DB context for tenant LLM service reads/writes.
- Added/updated tenant context, settings cache, attachment ingestion, BYOK, and tenant LLM tests.

### Phase 4 KB/RAG Lifecycle And Search Hardening

- Fixed KB remove behavior so stale PGVector documents are removed without broad basename deletion when names are ambiguous.
- Made KB replace safer by building replacement content before deleting old vector docs; failed replacement restores the previous source config and removes only newly created docs.
- Forced KB replacement to bypass existing vector-cache validation so replacement content is actually rebuilt before old documents are cleaned up.
- Rejected ambiguous KB document-removal aliases before endpoint helpers collapse duplicate basenames.
- Limited direct document deletion source-path cleanup to exact matches or one unambiguous basename match.
- Removed unique persisted source paths when update-based KB removal deletes by document id.
- Rejected ambiguous source-path-only KB removal basenames instead of silently choosing one duplicate.
- Rejected mixed indexed/source-path duplicate basenames instead of preferring the indexed document.
- Kept exact source-path KB removals exact-only so lower-level deletion cannot delete an indexed duplicate basename.
- Persisted and restored uploaded/S3 source paths in KB config.
- Added top-level and per-KB search timeout hardening that includes initialization work.
- Made `rerank=False` suppress configured rerankers.
- Rejected unknown metadata filter operators and bounded metadata filter nesting/list sizes, including direct PGVector calls.
- Added focused KB lifecycle/search hardening tests.

### Phase 4 Test Gate And Onboarding Docs

- Replaced the bespoke unified test runner with a thin pytest profile wrapper.
- Made the CI profile delegate to `scripts/run_ci_tests.sh` so the wrapper no longer approximates CI with a divergent pytest expression.
- Added the `system` pytest marker.
- Updated README and `.env.sample` guidance so no-DB mode is documented as health/docs only and local chat/SDK development points at real DB plus dev auth bypass.
- Fixed Docker quick-start docs and `docker/docker-start.sh dev --with-db` so the Postgres service/profile is actually included and the documented dev port matches the compose stack.
- Normalized `/api/v1/...` route vocabulary in architecture, SDK, and example docs.
- Rewrote test docs around pytest-native gates and artifact hygiene.

### Phase 4 Discovery And Runtime Surface Trim

- Replaced shallow/manual tool import behavior with a shared recursive, deterministic, fail-loud discovery primitive.
- Updated system tool seeding to use the shared discovery primitive.
- Removed manual package imports that masked missing nested tool modules.
- Removed generic planning/reflection DTO exposure from chat/config update surfaces while leaving runtime internals in place for existing workflows.
- Added discovery and endpoint coverage tests.

### Greenlight Follow-Up Fixes

- Addressed Greenlight warnings for ambiguous KB remove aliases, basename-wide source-path deletion, missing settings write tenant guards, and inactive tenant LLM configuration updates.
- Added focused regressions in `tests/unit/endpoints/test_kb_document_removal_safety.py`, settings cache tests, and tenant LLM service tests.

### Fresh Start

- Deleted the existing top-level `REVIEW.md`.
- Deleted the existing top-level `CHANGELOG-REVIEW.md`.
- Recreated both files from scratch after fresh current-tree review.

### Review Artifacts Added Or Replaced

- Replaced `docs/review/api.md` with a fresh API surface and endpoint-boundary audit.
- Replaced `docs/review/caching.md` with a fresh caching and latency audit.
- Replaced `docs/review/correctness.md` with a fresh correctness and bug audit.
- Added `docs/review/duplication.md` for duplication and redundancy findings.
- Replaced `docs/review/kb.md` with a fresh KB/RAG production-readiness review.
- Replaced `docs/review/onboarding.md` with a fresh developer onboarding audit.
- Added `docs/review/overengineering.md` for over-engineering and defensive cruft findings.
- Replaced `docs/review/quality.md` with a fresh code quality and AI-smells review.
- Replaced `docs/review/streaming.md` with a fresh streaming and failure-resilience review.
- Replaced `docs/review/tenancy.md` with a fresh tenant-scoping audit.
- Replaced `docs/review/tests.md` with a fresh test-suite audit.

### Flow Walkthroughs Added

- Added `docs/review/flows/01-chat-streaming.md`.
- Added `docs/review/flows/02-stream-failures-and-tool-errors.md`.
- Added `docs/review/flows/03-tool-and-subagent-execution.md`.
- Added `docs/review/flows/04-rag-query.md`.
- Added `docs/review/flows/05-concurrency-and-tenant-isolation.md`.
- Added `docs/review/flows/06-background-auth-and-scheduler.md`.

## Decisions Recorded

- The broad architecture is viable: FastAPI, database-per-tenant, typed event streaming, tool/sub-agent execution, PGVector RAG, and outbox persistence are the right broad primitives.
- Durable visible assistant streaming state is a required production contract and is now implemented for root assistant responses.
- Same-tenant ownership checks should fail closed where the user has no access; batch and attachment cases now follow that pattern.
- The production test gate should be pytest-native; the legacy runner is now only a profile wrapper.
- Broad file splitting is deferred by user direction.

## Not Changed

- Vapi call state remains process-global and should be tenant-scoped or removed before customer-facing use.
- Data-analysis local workspace/DuckDB isolation remains open and should be tenant-scoped or removed before customer-facing use.
- Admin/public route authorization policy remains open.
- Direct KB search user-wide/admin/agent-scope policy remains open.
- Full unified request/tenant scope primitive remains open after targeted tenant hardening.
- Broad large-file splitting was intentionally not done.
- Model-stream per-chunk timeout remains open.

## Verification Notes

- `uv run pytest tests/unit/framework/test_agent_durable_streaming.py tests/unit/framework/test_execution_service.py -q`: passed.
- Targeted endpoint, scheduler, tenant, KB, discovery, and coverage tests: passed.
- Follow-up targeted regression suite: 69 passed.
- `uv run python tests/runners/unified_test_runner.py --profile quick -- -q`: 1385 passed, 1 skipped.
- `uv lock --check`: passed.
- `uv run alembic heads`: passed with single head `0033_assistant_message_stream_states`.
- `uv run ruff check .`: passed.
- `git diff --check`: passed.

## Next Gate / Remaining Priority

Before external deployment, resolve:

1. Whether Vapi and data-analysis tools are in customer scope; tenant-scope or remove them.
2. Admin/public/direct LLM/direct KB route authorization policy.
3. Full unified tenant/request scope primitive.
4. Scheduler retry/advance policy by job kind and worker tenant inventory.
5. Model-stream per-chunk timeout and customer-facing policy for no-token terminal failures.
6. System/eval/live CI gates for the deployment environment.
