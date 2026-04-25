# AgentFlow Tests

Pytest collection is the source of truth. The compatibility runner in
`tests/runners/unified_test_runner.py` only maps legacy profile names to the
pytest commands below; do not add a second discovery list there.

## Test Gates

```bash
# Fast local feedback: isolated unit and schema/contract checks.
uv run pytest tests/unit tests/contract -m "not slow and not real_api and not live" --no-cov

# Component checks: subsystem behavior with controlled dependencies.
uv run pytest tests/component -m "not slow and not real_api and not live" --no-cov

# Integration gate: requires local Postgres/Redis when tests are database-backed.
uv run pytest tests/integration tests/security -m "not real_api and not live" --no-cov

# System gate: live server or external providers; run against an ephemeral env.
uv run pytest tests/e2e tests/api -m "e2e or live or real_api" --no-cov

# Eval implementation tests: fast tests for the eval tooling itself.
uv run pytest tests/unit/scripts/eval tests/unit/scripts/test_eval_run.py tests/unit/scripts/test_eval_utils.py --no-cov

# CI gate: skip-policy check plus the repository CI pytest expression.
uv run bash scripts/run_ci_tests.sh
```

The older command still works as a shim:

```bash
uv run python tests/runners/unified_test_runner.py --profile quick
```

## Directory Guide

- `tests/unit/` - pure Python behavior, no external services.
- `tests/contract/` - request/response schemas, SDK/server contracts, event shapes.
- `tests/component/` - one subsystem with controlled dependencies.
- `tests/integration/` - multiple AgentFlow components, often with Postgres/Redis.
- `tests/security/` - auth, tenant isolation, permissions, and vulnerability checks.
- `tests/api/` - HTTP/API behavior; many tests use ASGI clients, some need a live server.
- `tests/e2e/` - user journeys and system scenarios.
- `tests/knowledge/` - RAG/vector search focused tests.
- `tests/performance/` - benchmarks and performance validation.
- `tests/results/` - local/generated outputs only; keep `.gitkeep`, do not commit result files.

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

Avoid status-only API tests, fake hard-coded IDs, assertions that accept any
JSON shape, and unconditional skips that hide missing setup. Integration and
system tests should create realistic data, validate state changes, and clean up
after themselves.

## Local Artifact Hygiene

Bytecode and pytest caches are ignored by `.gitignore`; remove local leftovers
with:

```bash
find tests -type d -name __pycache__ -prune -exec rm -rf {} +
find tests -type f -name '*.pyc' -delete
find tests/results -type f ! -name .gitkeep -delete
```
