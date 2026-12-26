#!/usr/bin/env bash
# Exercise the installed distributions from a consumer directory, outside the checkout.
set -euo pipefail
project=$(mktemp -d)
cleanup() {
    if [[ -n ${server:-} ]]; then
        kill "$server" 2>/dev/null || true
        wait "$server" || true
    fi
    if [[ -n ${pg:-} ]]; then docker rm -f "$pg" >/dev/null; fi
    if [[ -n ${redis:-} ]]; then docker rm -f "$redis" >/dev/null; fi
    rm -rf "$project"
}
trap cleanup EXIT

uv venv "$project/venv"
export PATH="$project/venv/bin:$PATH"
# Start with the deployed Core dependency set, then let the SDK upgrade shared dependencies.
uv pip install --python "$project/venv/bin/python" -r "$RUNNER_TEMP/core-requirements.txt" dist/*.whl
uv pip install --python "$project/venv/bin/python" packages/sdk-python
uv pip check --python "$project/venv/bin/python"

pg=$(docker run -d --rm -e POSTGRES_PASSWORD=test -p 127.0.0.1::5432 pgvector/pgvector:pg16)
redis=$(docker run -d --rm -p 127.0.0.1::6379 redis:7-alpine)
export DATABASE_URL="postgresql://postgres:test@$(docker port "$pg" 5432)/postgres"
export REDIS_URL="redis://$(docker port "$redis" 6379)"
for attempt in {1..60}; do
    if docker exec "$pg" pg_isready -h 127.0.0.1 -U postgres; then break; fi
    sleep 1
done

cd "$project"
mkdir app config tools migrations
touch {app,config,tools,migrations}/__init__.py
export PYTHONPATH="$PWD"
python -m agentflow_core.scripts.db_migrate --migrations-only
python - <<'PY'
from pathlib import Path
import agentflow
from agentflow_core.extensions.migrations import build_migration_plan
import psycopg
import os

head = build_migration_plan([]).targets[0].head
with psycopg.connect(os.environ["DATABASE_URL"]) as db:
    assert db.execute("SELECT version_num FROM alembic_version").fetchall() == [(head,)]

import app, config, tools, migrations
for module in (app, config, tools, migrations):
    assert Path(module.__file__) == Path.cwd() / module.__name__ / "__init__.py"
PY

AGENTFLOW_ALLOW_NO_DATABASE=true DATABASE_URL='' agentflow-serve --host 127.0.0.1 --port 18729 &
server=$!
for attempt in {1..180}; do
    kill -0 "$server"
    if curl --fail --silent http://127.0.0.1:18729/health; then
        exit 0
    fi
    sleep 1
done
exit 1
