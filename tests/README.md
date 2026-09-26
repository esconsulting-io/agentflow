# AgentFlow Tests

Pytest collection is the source of truth. `pyproject.toml` defines markers;
broad gates should use direct pytest paths.

## Test Gates

```bash
# Fast local feedback: isolated unit checks, including schema/contract tests.
uv run pytest tests/unit -m "not slow and not real_api and not live and not performance" --no-cov -x

# Faster complete unit/component feedback: both CI partitions in parallel; each stops on its first failure.
make test-unit-parallel

# Component checks: subsystem behavior with controlled dependencies.
uv run pytest tests/component -m "not slow and not real_api and not live and not performance" --no-cov -x

# Integration gate: requires local Postgres/Redis when tests are database-backed.
# DATABASE_URL only locates the server: each pytest session creates, migrates, and drops its own
# test-session-* database, and refuses to open any database it did not create
# (tests/fixtures/session_database.py). TENANT is set by the session.
uv run pytest tests/integration tests/security -m "not real_api and not live" --no-cov

# System gate: live server or external providers; run against an ephemeral env.
uv run pytest tests/e2e tests/api -m "e2e or live or real_api" --no-cov

# Eval implementation tests: fast tests for the eval tooling itself.
uv run pytest tests/unit/scripts/eval tests/unit/scripts/test_eval_run.py tests/unit/scripts/test_eval_utils.py --no-cov

# CI gate: skip-policy check plus the repository CI pytest expression.
uv run bash scripts/run_ci_tests.sh

# Optional diagnostic: run core tests with coverage reporting.
make coverage
```

## Directory Guide

- `tests/unit/` - pure Python behavior, no external services.
- `tests/component/` - one subsystem with controlled dependencies.
- `tests/integration/` - multiple AgentFlow components, often with Postgres/Redis.
- `tests/security/` - auth, tenant isolation, permissions, and vulnerability checks.
- `tests/api/` - HTTP/API behavior; many tests use ASGI clients, some need a live server.
- `tests/e2e/` - user journeys and system scenarios.
- `tests/results/` - local/generated outputs only; keep `.gitkeep`, do not commit result files.

Live diagnostic programs and readiness reports belong in `scripts/manual/`, not pytest collection.

Pytest configuration lives in `pyproject.toml`, not a local `tests/pytest.ini`.

## Markers

Use the markers declared in `pyproject.toml`. The most common are:

- `unit`, `component`, `integration`, `api`, `e2e`, `system`, `evaluation`
- `database`, `live`, `real_api`, `requires_llm`
- `fast`, `medium`, `slow`, `very_slow`
- `streaming`, `sub_agents`, `knowledge`, `security`, `performance`
- `mock_only`, `flaky`, `regression`, `critical`, `smoke`

Prefer path selection for broad gates and markers for environment or speed
constraints.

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
find tests/results -type f ! -name .gitkeep -delete
```
