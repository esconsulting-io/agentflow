# AgentFlow Tests

Pytest collection is the source of truth. `pyproject.toml` defines markers;
broad gates should use direct pytest paths.

## Test Gates

```bash
# Fast local feedback: isolated unit checks, including schema/contract tests.
uv run pytest tests/unit -m "not real_api and not live and not performance" --no-cov -x

# Faster complete unit/component feedback: both CI partitions in parallel; each stops on its first failure.
make test-unit-parallel

# Component checks: subsystem behavior with controlled dependencies.
uv run pytest tests/component -m "not real_api and not live and not performance" --no-cov -x

# Integration gate: requires local Postgres/Redis when tests are database-backed.
# DATABASE_URL only locates the server: each pytest session creates, migrates, and drops its own
# test-session-* database, and refuses to open any database it did not create
# (tests/fixtures/session_database.py). TENANT is set by the session.
uv run pytest tests/integration tests/security -m "not real_api and not live" --no-cov

# System gate: live server or external providers; run against an ephemeral env.
uv run pytest tests/e2e tests/api -m "e2e or live or real_api" --no-cov

# Eval implementation tests: fast tests for the eval tooling itself.
uv run pytest tests/unit/scripts/eval tests/unit/scripts/test_eval_utils.py tests/unit/scripts/test_eval_replay_scope.py --no-cov

# One CI integration shard, exactly as CI runs it (needs DATABASE_URL and REDIS_URL).
make test-db SHARD=2/4

# The tests your changes affect, unit and integration, with nothing to set up but Docker. It stops after 2 minutes of
# tests and then says INCOMPLETE and how many are left to hosted CI. If nothing failed, that is enough to push.
make test-changed

# CI gate: skip-policy check plus the repository CI pytest expression.
uv run bash scripts/run_ci_tests.sh

# Optional diagnostic: run core tests with coverage reporting.
make coverage
```

## Directory Guide

The blocking CI lane comes from `scripts/ci_test_sharding.py`: `tests/unit/` and `tests/component/` run in the
service-free unit shards; every other directory runs in the database-security shards.

<!-- generated:test-directories by scripts/gen_test_docs.py; do not edit -->
| Directory | Holds | Blocking CI lane |
|---|---|---|
| `tests/api/` | HTTP/API behaviour through an ASGI client; a few tests need a live server | database-security shards; PostgreSQL and Redis |
| `tests/component/` | one subsystem with controlled dependencies; no services | unit shards; no services |
| `tests/e2e/` | user journeys against a live server or real providers | database-security shards; PostgreSQL and Redis |
| `tests/fixtures/` | shared fixtures and test data | helpers; no tests |
| `tests/integration/` | several AgentFlow components against PostgreSQL and Redis | database-security shards; PostgreSQL and Redis |
| `tests/performance/` | benchmarks and concurrency budgets | none: every module is deselected by marker |
| `tests/release/` | release tooling (unittest), also run by alpha-release.yml | database-security shards; PostgreSQL and Redis |
| `tests/security/` | authentication, tenant isolation and permission checks | database-security shards; PostgreSQL and Redis |
| `tests/stack_e2e/` | black-box HTTP suite against scripts/stack_e2e.sh, run by stack-e2e.yml | none: every module is deselected by marker |
| `tests/system/` | live journeys against real providers | none: every module is deselected by marker |
| `tests/unit/` | pure Python behaviour; no services | unit shards; no services |
| `tests/utils/` | test helpers and data factories | helpers; no tests |
<!-- /generated:test-directories -->

[Load benchmarks](../benchmarks/load/README.md) keep generated reports and tenant cleanup records under the ignored
`tests/results/` directory.

Live diagnostic programs and readiness reports belong in `scripts/manual/`, not pytest collection.

Pytest reads the repository’s `pyproject.toml`.

## Markers

Test directories own the unit/component/integration classification, so prefer path selection for broad gates and
markers for environment constraints.

<!-- generated:test-markers by scripts/gen_test_docs.py; do not edit -->
Registered in `pyproject.toml` (`--strict-markers` rejects any other). Blocking CI runs `-m` with `live`, `performance`, `real_api`, `release_history` excluded.

| Marker | Meaning | Blocking CI |
|---|---|---|
| `protected_behavior` | owns a registered security behavior for the protected-test gate (AF-5) | selected wherever the test lives |
| `integration` | exercises several AgentFlow components together, usually against PostgreSQL and Redis | database-security shards only; rejected under the unit-shard directories |
| `api` | exercises HTTP endpoints through an ASGI client or a live server | database-security shards only; rejected under the unit-shard directories |
| `e2e` | runs a complete user workflow end to end | database-security shards only; rejected under the unit-shard directories |
| `stack` | runs against the per-PR stack from scripts/stack_e2e.sh (tests/stack_e2e) | selected wherever the test lives |
| `real_api` | calls real provider APIs and needs their keys | deselected by default (`scripts/run_ci_tests.sh`) |
| `database` | needs the PostgreSQL test-session database | database-security shards only; rejected under the unit-shard directories |
| `live` | needs a running live server | deselected by default (`scripts/run_ci_tests.sh`) |
| `performance` | measures performance or a benchmark budget | deselected by default (`scripts/run_ci_tests.sh`) |
| `regression` | pins a specific production bug fix | selected wherever the test lives |
| `prepared_catalog` | copy the tenant from one bootstrapped catalog (tests/integration/conftest.py) | selected wherever the test lives |
| `release_history` | reads release tags with git show (runs in the CI lint job, which checks out full history) | deselected by default (`scripts/run_ci_tests.sh`) |
<!-- /generated:test-markers -->

The marker and directory tables are generated: run `python scripts/gen_test_docs.py` after changing markers, CI
selection or `tests/` directories. `TEST-1/test-docs` (`make rules`) fails when they are stale, or when this guide,
`CONTRIBUTING.md` or the testing rule names a marker, path or make target that does not exist.

## Writing Useful Tests

Place tests by the behavior they prove, not by the implementation file they
touch. A useful test should fail when a real workflow, contract, permission
boundary, persistence rule, or streaming lifecycle breaks.

Avoid status-only API tests, fake hard-coded IDs, print-only verdicts, assertions that accept any JSON shape,
source-inspection meta-tests, local-state passthroughs that never reach a consumer-visible event/status/score, and
skips that hide missing setup. Once blocking CI selects a test, a runtime skip is a failure. Integration and system
tests should create realistic data, validate state changes, and clean up after themselves. Retry, polling, and timeout
tests should control time rather than sleep for production-scale durations. See `tests/TESTING_GUIDELINES.md` for the
`blocked` vs `user_stopped` regression lesson.

When a tool's argument schema, runtime validation, or event envelope is part of the contract, invoke the decorated
tool through `Tool.run(...)` with an explicit `ToolRuntimeContext`; calling the wrapped Python function directly does
not exercise that boundary. For LLM workflows, keep the real operation and batch path, fake only the provider
transport, and assert semantic prompt content, strict response schema, generation configuration, effective model, and
terminal result propagation. Cross-service GraphQL compatibility is executable in the repository that owns the
schema and resolver; permissive dictionary fakes in AgentFlow must not stand in for that contract.

## Local Artifact Hygiene

Bytecode and pytest caches are ignored by `.gitignore`; remove local leftovers
with:

```bash
find tests -type d -name __pycache__ -prune -exec rm -rf {} +
find tests -type f -name '*.pyc' -delete
```
