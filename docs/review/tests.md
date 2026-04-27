# Test Suite Audit

Fresh current-tree assessment for production readiness. Scope: `AGENTS.md`, `.cursor/rules/05-testing-and-ops.mdc`, `pyproject.toml`, `tests/README.md`, `tests/runners/unified_test_runner.py`, `tests/conftest.py`, and representative tests across unit/component/integration/e2e/security/api.

Lightweight commands run:
- `find tests -type f -name 'test*.py' | wc -l`: 277 test files.
- `find tests -type f -name '*.pyc' | wc -l`: 813 checked/leftover bytecode files under `tests/`.
- `.venv/bin/python - <<'PY' ... UnifiedTestRunner() ...`: runner discovered only 20 test files. `quick=3`, `core=7`, `ci=10`, `full=16`, `production=2`, `security=20`, `smoke=5`.
- `uv run ...` was not usable in this checkout because `pyproject.toml` requires `uv==0.11.3` while the installed `uv` is `0.11.2`.

## Overall Assessment

The suite should not keep its current taxonomy/runner shape as the production-readiness gate. There are valuable tests here, but the suite has accreted categories, custom runner metadata, live scripts, mock-heavy ASGI endpoint tests, and old acceptance files faster than it has built a small set of trusted system tests.

The docs claim clean separation by scope and speed (`tests/README.md:30-66`, `.cursor/rules/05-testing-and-ops.mdc:7-37`), but the actual execution model is incoherent:
- `pyproject.toml:200-232` has broad marker support and direct pytest can discover all tests.
- `tests/runners/unified_test_runner.py:335-552` hard-codes 20 files out of 277.
- Runner profiles in `tests/config/test_runner_config.yaml` are more ambitious than what the runner can execute.
- Marker filtering is partially ignored by the runner (`tests/runners/unified_test_runner.py:554-616`), so named profiles can run the wrong tests.

Recommendation: simplify to pytest-native suites and delete or quarantine low-signal tests. Keep the best unit/component tests as regression checks, then build a small number of real integration gates around streaming lifecycle, tenant isolation, RAG correctness, tool invocation, failure injection, and concurrency.

## What Catches Regressions

- Tenant isolation has real signal when `DATABASE_URL` is configured. `tests/security/test_tenant_isolation.py:1-22` states the property clearly, seeds tenant-specific rows directly, and probes through the REST API. The client identity regression guard at `tests/security/test_tenant_isolation.py:114-161` is exactly the kind of test that catches a real production class of bug. This should be promoted, not hidden behind optional local state.
- Tool invocation has a good model in `tests/component/tools/test_user_tools_real_invocation.py:1-18`. It drives the real `Tool.run()` path and fakes only the outbound GraphQL transport at `tests/component/tools/test_user_tools_real_invocation.py:92-121`. This is the right boundary for deterministic component coverage.
- Some streaming component tests validate event ordering and persistence contracts through the real agent runner. Example: `tests/component/agents/test_final_response_marker_streaming.py:99-135` checks text-before-tool ordering and final response assembly; `tests/component/agents/test_final_response_marker_streaming.py:137-186` checks timeline segment persistence. These are useful, though they are still not full SSE/API lifecycle tests.
- API contract tests that use ASGI and assert auth/validation behavior are useful as route-level tests. `tests/e2e/test_smoke.py:21-47` is a small, clean boot/auth smoke check. `tests/api/test_attachments_api.py:149-168` catches request parsing and tenant propagation at the route boundary.

## Mock Theatre / Low-Signal Areas

- Many "API" tests replace the behavior that production most needs tested. `tests/api/test_cancellation_api.py:26-140` monkeypatches cancellation tracking, active-call lookup, async job status, execution status updates, child cancellation, and `asyncio.sleep`; the assertions at `tests/api/test_cancellation_api.py:151-196` mainly prove the route calls the fakes. This is contract coverage, not cancellation lifecycle coverage.
- Attachment endpoint tests similarly monkeypatch ingestion, search, metadata/content lookup, deletion, and S3 (`tests/api/test_attachments_api.py:31-138`). Keep a few request/response tests, but do not count this as storage, retrieval, or tenant-safety proof.
- `tests/e2e/system_scenarios/test_production_readiness.py` is marked both `mock_only` and `real_api` at `tests/e2e/system_scenarios/test_production_readiness.py:42-48`. That contradiction makes it unusable as a sign-off artifact.
- `tests/api/test_api_comprehensive.py` is a monolithic live-server script disguised as pytest. It is marked `flaky`, `live`, `real_api`, `slow`, `streaming`, and `sub_agents` at `tests/api/test_api_comprehensive.py:43-51`, uses a hard-coded localhost server at `tests/api/test_api_comprehensive.py:58-68`, and has ad hoc skip/fail behavior such as `tests/api/test_api_comprehensive.py:430-455`, `tests/api/test_api_comprehensive.py:679-681`, and `tests/api/test_api_comprehensive.py:1137-1139`. Delete or quarantine it.
- `tests/api/test_tool_approval_api.py:21-59` skips on environment/server parse errors and uses hard-coded conversation/message IDs. This conflicts with the project's own rules against skip-heavy and fake-ID tests (`.cursor/rules/05-testing-and-ops.mdc:75-101`).
- The RAG quality tests have intent but weak or broken grounding. `tests/e2e/user_journeys/test_kb_retrieval_accuracy.py:53-102` hard-codes keyword expectations, then computes approximate recall from `expected_min_results` at `tests/e2e/user_journeys/test_kb_retrieval_accuracy.py:117-128`. `tests/integration/knowledge_integration/test_knowledge_base_search_integration.py:153-165` looks under `tests/integration/fixtures/sample_documents`, but the sample files are actually under `tests/fixtures/sample_documents`, so this fixture is stale.

## Runner / Taxonomy Findings

### P0 - Structural Sign-Off: Replace The Unified Runner As The Source Of Truth

`tests/runners/unified_test_runner.py` should not be the production-readiness gate. Discovery is hard-coded (`tests/runners/unified_test_runner.py:340-543`) and misses ~93% of test files. It duplicates `tests/integration/knowledge_integration/test_knowledge_base_search_integration.py` under two names (`tests/runners/unified_test_runner.py:435-475`). It marks API tests as `requires_server=True` while invoking them as plain scripts (`tests/runners/unified_test_runner.py:476-505`), even though several are ASGI in-process tests.

The filter logic ignores profile `markers` (`tests/runners/unified_test_runner.py:569-604` only copies categories/speeds/exclude markers). Result: the `security` profile from `tests/config/test_runner_config.yaml` selected all 20 hard-coded tests, not security tests. The `production` profile selected only two tests and excluded `test_production_readiness.py` because it is `medium` speed despite being category `real`.

Action: stop routing CI through this runner. Replace it with 3-5 pytest commands backed by marker/path selection. Keep a tiny wrapper only if it shells out to pytest path/marker expressions without maintaining a second discovery system.

### P1 - Structural Sign-Off: Collapse The Taxonomy

Current labels overlap too much: `api`, `integration`, `e2e`, `live`, `real_api`, `mock_only`, `slow`, and `streaming` are combined inconsistently. The README says e2e uses full system integration (`tests/README.md:56-60`) while actual e2e includes ASGI smoke tests (`tests/e2e/test_smoke.py:1-4`) and mock-only production readiness (`tests/e2e/system_scenarios/test_production_readiness.py:42-48`).

Action: simplify to:
- `unit`: pure functions/classes, no network, no DB.
- `contract`: ASGI route/schema/auth tests with mocked collaborators.
- `integration`: real Postgres/Redis/storage where relevant; external LLMs mocked at transport.
- `system`: live server or deployed env, explicit credentials, small count.
- `eval`: LLM/RAG quality scoring, not normal regression CI.

Delete `core` as a category and stop using speed as taxonomy. Use `slow` only as an execution hint.

### P1 - Localized Cleanup: Remove Stubs From Global Root Fixtures

`tests/conftest.py` globally replaces modules such as `fitz`, `sentence_transformers`, `bs4`, `framework.knowledge.sources.url`, and `faiss` (`tests/conftest.py:51-105`). That makes collection easier but can mask missing dependencies and disable real document/RAG behavior for tests that think they are integration tests.

Action: move these stubs into the few unit tests that need them. Integration and RAG tests should fail loudly if their dependency contract is missing.

### P1 - Localized Cleanup: Quarantine Live/Real Scripts

Files like `tests/api/test_api_comprehensive.py`, `tests/api/test_llm_service_api.py`, and `tests/e2e/system_scenarios/test_real_end_to_end.py` should not sit in the same discoverable path as normal CI tests. They mix live localhost, real APIs, ad hoc test clients, print-based reporting, and environment skips.

Action: move to `tests/system/live/` or `scripts/probes/`, require explicit `--run-live` or environment gates, and rewrite only the handful of scenarios worth keeping as deterministic integration tests.

### P2 - Localized Cleanup: Delete Noise And Generated Artifacts

There are 813 `.pyc` files under `tests/`. They add noise to review and discovery. There are also many duplicate endpoint tests that only assert status codes or fake-call plumbing after monkeypatching the full implementation.

Action: remove bytecode artifacts from the tree and add/verify ignore coverage. For tests, bias toward deletion unless a file protects a named contract or real state transition.

## Proposed Replacement Strategy

### CI Gate

Use pytest directly:
- Fast PR gate: `pytest tests/unit tests/contract -m "not slow and not real_api and not live" --no-cov`
- Integration gate: `pytest tests/integration tests/security -m "not real_api and not live"`, with Postgres and Redis provisioned.
- Nightly system gate: `pytest tests/system -m "live or real_api"` against an ephemeral environment.
- Eval gate: run RAG/LLM quality datasets separately from unit/integration regressions.

Keep coverage reporting, but do not force coverage through every local command. `pyproject.toml:203` currently enables coverage globally, which is why the custom runner disables coverage in subprocesses at `tests/runners/unified_test_runner.py:632-639`.

### Required Integration Tests

Build a small sign-off suite with real state and bounded mocks:

1. Streaming lifecycle: ASGI or live-server test that starts an agent run, consumes SSE through start/delta/tool/approval/end events, verifies monotonic seq values, persists timeline rows, disconnects mid-stream, then verifies cancellation/cleanup.

2. Tenant isolation: promote `tests/security/test_tenant_isolation.py` into required integration CI with ephemeral tenant DBs. Extend it to files/attachments, executions, background jobs, vector tables, and cache keys. Keep the direct DB seed plus REST probe pattern.

3. RAG correctness: create a fixed corpus in Postgres/pgvector, ingest through the real pipeline, search through the same API/tool path production uses, and assert top-k document IDs plus citation/source metadata. Replace keyword-only "accuracy" with golden query expectations and failure diagnostics.

4. Tool invocation: copy the pattern from `tests/component/tools/test_user_tools_real_invocation.py`. Drive real `Tool.run()` and agent tool dispatch. Fake only external HTTP with `httpx.MockTransport`; assert schema validation, auth propagation, event ordering, result serialization, and error wrapping.

5. Failure injection: inject DB timeout, Redis outage, vector-search error, tool exception, LLM stream interruption, S3 failure, and cancelled background job. Assert user-visible SSE/API errors, retry boundaries, persisted terminal status, and no leaked active calls.

6. Concurrency: run parallel executions for the same tenant and different tenants. Assert sequence reservation uniqueness, no contextvar tenant bleed, cancellation only affects the targeted call, and concurrent RAG/tool calls do not cross-pollinate caches.

## Delete / Keep Guidance

Delete or quarantine:
- `tests/api/test_api_comprehensive.py`
- live localhost scripts under `tests/api/` that skip on environment availability
- mock-only "production readiness" files
- duplicated endpoint files that patch every collaborator and only assert fake-call plumbing
- stale RAG tests with broken fixture paths or approximate keyword metrics

Keep and strengthen:
- `tests/security/test_tenant_isolation.py`
- `tests/component/tools/test_user_tools_real_invocation.py`
- focused streaming component tests that validate event order and persistence contracts
- small ASGI contract tests for auth, validation, and response schemas
- unit tests around pure parsing, filtering, SQL safety, prompt/artifact discovery, and deterministic service logic

## Sign-Off Bar

Production readiness should not mean "large suite passes." It should mean these six properties are covered by trusted tests:
- A streamed run can complete, persist, cancel, and recover correctly.
- Tenant/user boundaries hold across REST, DB, cache, tools, attachments, and vector search.
- RAG returns the expected source documents for known corpora.
- Tool calls exercise the real framework dispatch path.
- Failures land in terminal states without orphaned jobs or active calls.
- Concurrent runs preserve ordering, isolation, and idempotency.

Until that exists, the current suite is useful as a regression mine, but not as a production sign-off gate.
