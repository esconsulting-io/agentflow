# Test-Suite Rebuild Plan — Phase 2 Deep Dive

**Context:** ~237 test files, CI coverage 44.19% (up from 21% per older memory, confirmed by recent CI runs). Existing suite relies heavily on mocks that don't exercise the real auth/DB/LLM boundaries. Multi-tenant on day 1 means **tenant isolation tests are non-negotiable before external deployment.**

*Note: captured from sub-agent analysis under read-only constraints. Expand with per-file annotations in a follow-up pass if needed before Phase 4.*

---

## 1. Triage summary

| Bucket | File count | Criterion |
|---|---|---|
| **KEEP** | ~94 | Test exercises real behaviour (real fixtures, DB constraints, or framework mechanics). No changes needed. |
| **REWRITE** | ~67 | Correct invariant being tested, but the mocks obscure the bug a real test would catch. Same intent, swap mocks for real fixtures. |
| **DELETE** | ~76 | No signal: duplicate coverage (28), mock-theatre (32), or unmaintainable (16). |

Deletion is the largest bucket. CI runtime drops and the remaining suite gets sharper.

### KEEP examples
- `tests/unit/framework/test_cancellation_core.py` — asyncio.Event mechanics are the whole point; no mocks needed.
- `tests/unit/framework/test_framework_contracts.py` — registry invariants, import-time checks.
- `tests/unit/framework/test_artifact_type_cache.py`, `test_prompt_block_cache_invalidation.py` (added in PR #313) — real DB, real invalidation, real signal.
- Contract tests that assert on Pydantic model shape / message normalisation.

### REWRITE examples
- `tests/api/test_attachments_api.py`, `test_cancellation_api.py` — large monkeypatch fixtures stubbing out DB, S3, auth. Convert to testcontainers + real Auth0-shaped JWTs.
- `tests/integration/agent_workflows/` — many rely on `TestServiceFactory.create_mock_llm_service()`. Swap for a small VCR-style record/replay layer keyed by test name.
- `tests/e2e/test_integration_mock.py` — 850 LOC testing framework event streaming against fake agents. Keep the structure, swap mocks for a fixture agent with one real tool.

### DELETE examples
- Duplicate payload tests (e.g., 5 parametrised variants of the same endpoint call where only the payload wording differs).
- Tests marked `mock_only` or `development_only` that don't exercise framework invariants.
- Legacy workflow tests targeting code paths that no longer exist (surface via `pytest --collect-only` + import-error check).

## 2. Critical new tests — shape, not code

### `tests/security/test_tenant_isolation.py` — **most load-bearing new test**
Multi-tenant on day 1 makes this the #1 prod-readiness gate. Matrix shape:
- Provision 2 real test tenants via `TenantProvisioner` in a fixture.
- For each resource type (conversation, KB, artifact, attachment, setting, approval, task, skill, prompt_config, scheduled_job):
  - Tenant A creates one.
  - Tenant B authenticates with a valid Auth0-shaped JWT scoped to B.
  - B attempts to GET / LIST / UPDATE / DELETE A's resource by ID.
  - Assert HTTP 404 or 403, **never** a 200 with A's data.
- Also assert that A's row doesn't appear in B's LIST responses (silent leak is harder to catch than a direct GET).
- Run inside CI using testcontainers Postgres.

### `tests/integration/streaming/test_stream_failures.py`
Four scenarios, each a separate test with a named fixture:
1. **Model timeout mid-stream.** Patch LiteLLM to raise `asyncio.TimeoutError` after yielding 10 chunks. Assert: terminal `Event.error` emitted, conversation_part row for that turn exists with `status != 'running'`, pre-failure content persisted (once outbox lands), dedup lock released.
2. **Tool exception mid-stream.** One tool raises after 1s. Assert: sibling tools complete, tool-completion row for the failed tool has `status='failed'`, error_info populated, terminal event emitted.
3. **Client disconnect.** Client drops after 5 chunks. Assert: dedup lock released, SSE slot released, fire-and-forget persistence completes (once outbox lands).
4. **SIGTERM simulation.** `app.state` shutdown triggered mid-stream. Assert: in-flight stream completes or errors cleanly, outbox table has the pending writes, reconciler picks them up in a next-tick test.

### `tests/integration/test_real_tool_invocation.py`
One happy-path test per tool family. Requires WireMock or equivalent for external APIs (Salesforce, Gmail, Asana, etc.):
- `test_records_tool_happy_path` — records tool → real DB read → result returned.
- `test_emails_tool_happy_path` — emails tool → WireMock'd Gmail/Graph API → result returned.
- `test_tasks_tool_happy_path`, etc.
- Assert correct arguments sent to external API (parameter binding), correct response parsing, conversation_part rows written.

### `tests/integration/test_concurrency.py`
Race conditions that mocks hide:
- **Same-conversation concurrent messages (N=10).** All post to one conversation in parallel. Assert `conversation_parts.seq` is strictly monotonic, no gaps, no duplicates, no FK violations.
- **Different-tenant concurrent requests (M=20 across 2 tenants).** Mixed load. Assert no cross-tenant leakage in logs, metrics, or DB.
- **Cache invalidation race.** Update a KB while another request is reading it. Assert reader sees either pre- or post-state, never a mix.
- **Approval race.** Two admins approve the same request concurrently. Assert one succeeds, one gets a 409, no double-approval.

## 3. Fixture architecture

New `tests/fixtures/` layout:

```
tests/fixtures/
├── tenants.py           # TenantFactory — provisions real tenant DBs via TenantProvisioner, cleans up after each test
├── jwts.py              # JWTFactory — generates Auth0-shaped JWTs with valid signatures for a test issuer
├── containers.py        # testcontainers setup: Postgres (with pgvector), Redis, WireMock
├── agents.py            # AgentFactory — seeds a minimal MainAgent + one SubAgent + one tool in a test tenant
├── conversations.py     # ConversationFactory — creates a conversation with seeded history
├── http_client.py       # Async HTTPX client wired to the FastAPI app + a valid JWT
└── vcr_llm.py           # VCR-style record/replay for LLM responses, keyed by test name
```

**Session-scoped:** container lifecycle (containers stay up for the whole test run).
**Function-scoped:** tenant lifecycle (fresh tenant per test, drop-at-teardown for isolation).

## 4. CI profile proposal

Two-stage:

| Profile | Runtime | Scope | When it runs |
|---|---|---|---|
| **fast** | 3–5 min | Unit tests + contract tests + invariants that don't need containers | Every PR, every push (blocking) |
| **comprehensive** | 15–30 min | All real-fixture tests (tenant isolation, streaming failures, tool invocation, concurrency) plus the fast set | Nightly + merge-to-main (blocking on main, informational on PR) |

Keep the existing `quick` / `core` / `real` profiles for ad-hoc local runs. Retire `ci` / `full` once the two-stage CI lands.

## 5. Invariants covered vs. not

| Invariant | Before | After |
|---|---|---|
| Tenant isolation | ❌ | ✅ `test_tenant_isolation.py` |
| Streaming durability under failure | ❌ | ✅ `test_stream_failures.py` (once outbox lands) |
| Tool contract correctness | Weak (mocked) | ✅ `test_real_tool_invocation.py` |
| Concurrency / race safety | ❌ | ✅ `test_concurrency.py` |
| Cache invalidation | Partial (new unit tests from PR #313) | ✅ extended in concurrency test |
| Registry idempotency | ✅ (framework contracts) | ✅ |
| Auth enforcement | Weak (mocked) | ✅ covered by tenant isolation tests |
| RAG retrieval correctness | ❌ (out of scope) | Still out of scope — per engagement decision |

## 6. Implementation sequencing

Land the rebuild incrementally, not all at once. User preference for incremental builds applies doubly here.

| Week | Landing | Gates |
|---|---|---|
| 1 | Fixture infrastructure (`tests/fixtures/*`) + testcontainers wiring + delete the 76 no-signal tests in one PR | Per-fixture unit tests prove the fixtures work |
| 2 | `test_tenant_isolation.py` (all resource types) + CI "comprehensive" profile definition | Tenant isolation passing in comprehensive, not yet gating |
| 3 | `test_concurrency.py` + make comprehensive profile gating on main | Concurrency tests stable (no flakes) |
| 4–5 | `test_stream_failures.py` — lands *after* the outbox (Tier-1 fix), since it asserts on outbox behaviour | Outbox PR merged first |
| 6–7 | `test_real_tool_invocation.py` — one tool family per PR | WireMock recordings checked in per family |
| 8–9 | Rewrite the REWRITE-bucket tests incrementally; retire mocked versions as real versions land | Coverage number trends up as rewrites land |

## 7. Things explicitly NOT part of this plan

- **Coverage % as a goal.** Coverage is a proxy metric. The goal is "every invariant the customer cares about has a test that catches regression." We track invariants, not percentages.
- **RAG correctness golden-set.** Out of scope per engagement decision.
- **Load tests.** Separate effort; not part of this rebuild.
- **Fuzzing / property-based tests.** Deferred. Hypothesis could find edge cases in artifact parsing and message normalisation, but not urgent.
