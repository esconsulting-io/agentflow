# Contributing to AgentFlow

Thank you for helping improve AgentFlow. This guide covers local setup, the checks a change must pass, and what a
pull request needs. Everyone taking part follows the [code of conduct](.github/CODE_OF_CONDUCT.md). Report security issues
privately as described in [SECURITY.md](.github/SECURITY.md), not in a public issue.

This repository is AgentFlow Core. To build your own agents, tools, and content, write an extension instead of
changing Core: see [Extending AgentFlow](docs/guides/extending-agentflow.mdx) and the runnable
[`examples/hello_extension/`](examples/hello_extension/).

## Development setup

Requirements: Python 3.11 or 3.12, [`uv`](https://docs.astral.sh/uv/) 0.13.x (CI and Docker pin 0.13.4; use that
version when you regenerate `uv.lock`), Docker for PostgreSQL (with pgvector) and Redis, and an API key for at least
one LLM provider.

```bash
uv sync --locked
cp .env.sample .env
```

Uncomment the minimal block at the top of `.env`:

```bash
OPENAI_API_KEY=sk-...                 # or another provider key
DATABASE_URL=postgresql://postgres:postgres@postgres:5432/agentflow
DEV_AUTH_BYPASS=true                  # local only; refused outside development environments
DEV_TENANT_NAME=agentflow
TENANT=agentflow
TENANT_NAMES=agentflow
PREWARM_TENANTS=agentflow
ENCRYPTION_KEY=...                    # openssl rand -hex 32; needed to save tenant secrets
```

Migrate the database before starting the development API:

```bash
make db-migrate-docker     # start PostgreSQL, run Alembic migrations and sync the system catalog
make dev-db                # API on http://localhost:8001, PostgreSQL and Redis in Docker
make health
```

[Send Your First Chat](README.md#send-your-first-chat) in the README sends a request to the running stack. To run the API on the host
instead, point `DATABASE_URL` and `REDIS_URL` at reachable services, run `make db-migrate`, then start Uvicorn as
shown in the README. `.env.sample` documents every setting; everything other than the database, Redis, the dev auth
bypass, and one provider key is optional.

## Project conventions

The rules in [`.cursor/rules/`](.cursor/rules/) and [`AGENTS.md`](AGENTS.md) apply to every change. The ones
reviewers check most often:

- Fix the root cause. Required data has no `or`/default fallback: fail loudly instead.
- One source of truth per behavior. Delete superseded code in the same change.
- Imports are absolute (`ruff` enforces this). Format with `ruff format` at a 120-character line length.
- Comments and docstrings describe what the code is and does, not its history.
- No customer-, tenant-, or deployment-specific content in this repository. Product content belongs in an
  `AgentFlowExtension` (see [Extending AgentFlow](docs/guides/extending-agentflow.mdx)); hosts, tenants and credentials come from
  configuration.
- No hard-coded model ids in framework code: calls resolve through the tenant model waterfall (explicit choice,
  tenant Default model, cheapest enabled capable model, or a clear error).

## Checks

Run these before opening a pull request:

```bash
uv run ruff check . --fix && uv run ruff format .
uv run pyright
make test-quick            # fast unit suite
```

Tests go through real entry points (endpoints, services, tools) with only external HTTP stubbed; see
[`tests/README.md`](tests/README.md), the canonical test guide (markers, directories and which CI lane runs each).
Add or change tests for any behavior you change.

### Running tests

- **No services:** `make test` runs `tests/unit` and `tests/component`. They are hermetic: no PostgreSQL, Redis or
  network beyond loopback. CI runs the same tiers in its unit shards.
- **Sandbox assets:** `make test-env` provisions what CI's test environment does, checks SugarBun, and provisions the Pyodide
  assets (`agentflow_core/scripts/fetch_pyodide_assets.py`) and the semantic chunking model, under `~/.cache`. Re-running it
  changes nothing once they are in place.
- **Database tier:** every other test directory needs PostgreSQL (with pgvector) and Redis. `DATABASE_URL` only
  locates the server: each pytest session creates, migrates and drops its own `test-session-*` database. With the
  Docker services from `docker compose --profile database up -d postgres redis`:

  ```bash
  export DATABASE_URL=postgresql+asyncpg://postgres:postgres@localhost:5432/postgres
  export REDIS_URL=redis://localhost:6379/0
  make test-db SHARD=2/4      # the shard CI runs as "test / integration shard 2"
  make test-db                # the whole tier in one process
  ```

  `make test-db` runs `scripts/run_ci_tests.sh` with `CI_TEST_SHARD=serial` and the same shard index, total and
  environment as the CI job, so a red CI shard reproduces with its number. The whole tier takes about 80 minutes in
  one process (`scripts/ci_serial_durations.json`); CI splits it across machines
  with many workers each. Pass pytest flags with `ARGS="--collect-only -q"`.
- **While you work:** `make test-changed` runs the unit and integration tests your changes affect. It needs only
  Docker: it starts PostgreSQL and Redis, starts fewer workers when the machine is busy, and stays warm between runs.
  It runs for at most 2 minutes of tests: first the test files you edited, then a few tests of everything you changed,
  then the rest, quickest first. If tests are left, its last line starts with `INCOMPLETE` and says how many. That is
  enough to push if nothing failed: hosted CI runs every test and must be green before a merge. `BUDGET=5` allows
  5 minutes, `ALL_AFFECTED=1` runs all affected tests, and `ALL=1` runs every test. To run particular tests, name them:
  `make test-changed ARGS="tests/integration/test_agent_archived_at.py -k restorable"`. The first run builds an image.
  It picks tests with a map of which tests use which code, recorded hourly on `main` and downloaded with `gh`
  (sign in once with `gh auth login`). Without a usable map it says so and picks by imports, which selects far more.
  It uses the newest map of a commit your branch contains. Tests added or changed after that commit always run.
  It is a shortcut: it misses effects that travel only through the database, and CI still runs everything.

Never commit secrets. CI runs gitleaks with [`.gitleaks.toml`](.gitleaks.toml); mark a confirmed fake fixture on its
line with `pragma: allowlist secret`.

## Database migrations

Create Alembic revisions with `make db-new-migration MSG="..."`. Migrations only go forward in deployments
([`docs/compatibility.md`](docs/compatibility.md#migrations) is the policy): give each revision a `downgrade()` that
is a real inverse for development and tests, or that raises `IrreversibleMigration("<why>")`
(`agentflow_core/migrations/irreversible.py`) when undoing it would lose data. Rule MIG-3 (`make rules`) enforces this in CI.
See [`agentflow_core/migrations/README.md`](agentflow_core/migrations/README.md) for the full rules. Check for multiple heads with
`uv run python -m scripts.alembic_cli heads` before you push.

## Pull requests

- Keep each pull request to one change, with a description of what changed, why, and which tests ran.
- Update the documentation that describes the behavior you changed.
- Fill in the [pull request template](.github/PULL_REQUEST_TEMPLATE.md).
- A reviewer must approve before merge. The automated AI code review runs only on branches in this repository, so
  pull requests from forks do not get it.

## License

AgentFlow is licensed under the [Apache License 2.0](LICENSE). As section 5 of the license says, a contribution you
submit is under the same license unless you state otherwise.

If you contribute from a fork, sign off every commit with `git commit -s`. This adds a `Signed-off-by` line with your
name and email, and certifies the [Developer Certificate of Origin](https://developercertificate.org): that you wrote
the change or otherwise have the right to submit it. CI checks that the line matches the commit author's email. To sign
commits you already made, run `git rebase --signoff main` and force-push your branch.

Third-party code or assets you add keep their own license:
include its text and list it in [`NOTICE`](NOTICE).
