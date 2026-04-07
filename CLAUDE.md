# CLAUDE.md - AgentFlow

## Project
Production AI agent framework: FastAPI backend, modular agents with tool-sharing, knowledge base (RAG), real-time streaming. No frontend in this repo.

## Quick Start
```bash
source venv/bin/activate
uvicorn main:app --reload --port 8000   # Local dev
make dev                                 # Docker dev
make start                               # Docker prod
```

## Rules (Shared with Cursor)
Detailed rules are in `.cursor/rules/*.mdc` and symlinked into `.claude/rules/*.md`.
Both tools read the same canonical files — edit in `.cursor/rules/` to update both.

| File | Covers |
|------|--------|
| `00-project-overview` | Directory structure, architecture, multi-tenancy, deployment |
| `01-code-conventions` | Imports, formatting (ruff, 120 chars), security, execution protocol |
| `02-agents-and-tools` | Agent roster, factory registration, @tool/@sub_agent decorators, LLM, skills, SDK |
| `03-api-and-streaming` | Endpoint files, URL patterns, SSE, cancellation, auth |
| `04-knowledge-bases` | RAG pipeline, PGVector, document sources, search, KB endpoints |
| `05-testing-and-ops` | Test runner, quality standards, eval pipeline, meta-loop, evals dashboard, Makefile, migrations, Docker |

## Git Workflow
- **All work MUST go through a feature branch and pull request.** Never commit directly to `dev` or `main`.
- Create a new branch before starting any work (`git checkout -b <prefix>/<description>`).
- Push the branch and open a PR against `dev` for review. No exceptions.

## Critical Reminders
- **Formatter**: `ruff format .` (not black). Line length: 120. Config in pyproject.toml.
- **Imports**: Absolute only. Relative imports banned by ruff TID rule.
- **litellm**: Pinned to 1.82.6. Versions 1.82.7/1.82.8 were compromised (supply chain attack, 2026-03-24). Do not upgrade without verification.
- **Datadog LLM Observability**: Keep `ddtrace>=3.17.0` for `LLMObs.annotation_context()`, prompt tracking, and Responses API support. Use `DD_TRACE_ENABLED=true`, `DD_LLMOBS_ENABLED=true`, and a lowercase `DD_LLMOBS_ML_APP` when enabling LLM traces.
- **Python**: 3.12 in CI/Docker. 3.11+ minimum local.
- **Database**: Database-per-tenant architecture. Migrations start at `0001_baseline_schema.py`.
- **Agent registration**: `AgentFactory.register_implementation()` in `agents/__init__.py` — not decorators.
- **@sub_agent**: Parameter is `master_agents=` (plural). Base class is `SubAgent`, not `Agent`.
- **Eval Dashboard**: All eval runs MUST be uploaded to `https://agentflow-evals.syncly-prod.workers.dev/`. Use `python -m scripts.eval.experiment` (auto-uploads) or `python -m scripts.eval.upload` manually. Override URL with `EVALS_DASHBOARD_URL` env var.

## Common Commands
```bash
# Format & lint
ruff check . --fix && ruff format .

# Test
python tests/runners/unified_test_runner.py --profile quick   # Fast feedback
python tests/runners/unified_test_runner.py --profile ci      # Before merge
pytest tests/unit/ -v                                          # Direct pytest

# Database
make db-migrate                    # Run migrations
scripts/migrate_all_databases.sh   # All tenants
alembic heads                      # Check for conflicts

# Docker
make dev          # Development
make start        # Production
make test         # Run tests in container
make db-shell     # psql shell

# Eval & Meta-Loop
python -m scripts.eval.run --dataset eval_datasets/meta_benchmark.json --tag baseline
python -m scripts.eval.judge --dataset eval_datasets/meta_benchmark.json --results results.tsv --output scored.tsv
python -m scripts.eval.experiment --dataset eval_datasets/meta_benchmark.json --baseline-tag baseline --experiment-tag v2
python -m scripts.eval.upload --scored scored.tsv --dataset-id meta_benchmark --tag v2
python -m scripts.meta_loop --dataset eval_datasets/meta_benchmark.json --autonomous --max-iterations 10
python -m scripts.eval.tool_map                    # Dump tool-agent mapping
```

## Key Files
| Path | Purpose |
|------|---------|
| `main.py` | Entry point (thin shim, imports from `app/asgi.py`) |
| `app/asgi.py` | Actual FastAPI app: CORS, middleware, router mounting |
| `agents/__init__.py` | Agent factory registration (10 agents) |
| `framework/agents/agent.py` | Base Agent class (~1537 lines) |
| `framework/models/executable.py` | Executable ABC (base for agents + tools) |
| `framework/decorators/tool.py` | @tool decorator |
| `framework/decorators/sub_agent.py` | @sub_agent decorator |
| `framework/knowledge/knowledge_base.py` | Core KB implementation |
| `framework/database/postgresql.py` | PostgreSQL layer (~1966 lines) |
| `framework/database/tenant_database.py` | Multi-tenant DB management |
| `framework/llm/litellm_service.py` | Multi-provider LLM abstraction |
| `config/settings.py` | Centralized configuration |
| `app/endpoints/__init__.py` | Router registration |
| `pyproject.toml` | Ruff + pytest configuration |
| `.pre-commit-config.yaml` | Pre-commit hooks (ruff, bandit, detect-private-key) |
| `docker-compose.yml` | Services: API, Redis, PostgreSQL, Nginx, DataDog |
| `framework/observability/trajectory.py` | ATIF v1.6 trajectory serializer |
| `meta/program.md` | Meta-agent directive for recursive self-improvement |
| `scripts/meta_loop.py` | Autonomous improvement loop orchestrator |

## Large Files (Consider Refactoring)
| File | Lines |
|------|-------|
| `tools/records/records_tools.py` | ~2543 |
| `framework/database/postgresql.py` | ~1966 |
| `framework/knowledge/knowledge_base.py` | ~1748 |
| `framework/knowledge/vectordb/pgvector_db.py` | ~1525 |
| `app/endpoints/emails.py` | ~1530 |

## Environment
- Copy `.env.sample` to `.env` and fill in credentials
- `requirements.txt` — production deps; `requirements-dev.txt` — dev deps
- `pyrightconfig.json` — type checking (basic mode)
- Database: set `DATABASE_URL` for PostgreSQL or leave unset for in-memory mode
