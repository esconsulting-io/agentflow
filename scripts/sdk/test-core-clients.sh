#!/usr/bin/env bash
# The Core environment is prepared by the caller. The clients use their own packages.
set -euo pipefail
repo=$(pwd)
stage=$(mktemp -d)
core_python=${CORE_PYTHON:-"$repo/.venv/bin/python"}
# Uvicorn binds a free port and reports it once the server is ready.
LOCAL_DEVELOPMENT=true ENVIRONMENT=test DEV_AUTH_BYPASS=true DEV_TENANT_NAME=sdk-test \
  AGENTFLOW_ALLOW_NO_DATABASE=true AGENTFLOW_EXTENSION_MODULES='' PYTHONPATH=. \
  "$core_python" -m uvicorn agentflow_core.app.asgi:app --lifespan off --host 127.0.0.1 --port 0 >"$stage/server.log" 2>&1 &
pid=$!
trap 'kill "$pid" 2>/dev/null || true; wait "$pid" 2>/dev/null || true; rm -rf "$stage"' EXIT
endpoint=""
for ((attempt=0; attempt<120; attempt++)); do
  endpoint=$(sed -n 's/.*Uvicorn running on \(http:\/\/127\.0\.0\.1:[0-9]*\).*/\1/p' "$stage/server.log")
  [[ -z "$endpoint" ]] || break
  kill -0 "$pid" 2>/dev/null || break
  sleep 1
done
[[ -n "$endpoint" ]] || { cat "$stage/server.log"; exit 1; }
export SDK_TEST_ENDPOINT="$endpoint"
export SDK_TEST_SPEC="$repo/contracts/openapi/agentflow.openapi.json"
artifacts=${1:-"$repo/.scratch/packages"}
sdk_version=$(node -p "require('./packages/sdk-ts/package.json').version")
py_version=$("$core_python" -c 'import tomllib; print(tomllib.load(open("packages/sdk-python/pyproject.toml","rb"))["project"]["version"])')
cp "$repo"/scripts/sdk/tests/{wire.mjs,wire.py,wire.json,run-events.mts} "$stage/"
cd "$stage"
echo '{"private":true}' > package.json
npm install --ignore-scripts --no-audit --no-fund "$artifacts/es-agentflow-sdk-$sdk_version.tgz"
uv venv --python 3.11 .venv
uv pip install --python .venv/bin/python "$artifacts/agentflow-$py_version-py3-none-any.whl"
"$repo/packages/node_modules/.bin/tsc" --ignoreConfig --noEmit --strict --skipLibCheck --target es2022 --module nodenext run-events.mts
node wire.mjs
.venv/bin/python wire.py
node --input-type=module >"$stage/typescript-result" <<'JS'
import assert from "node:assert/strict";
import {createClient, listAvailableModelsApiV1ModelsGet} from "@es-agentflow/sdk";
const client = createClient({baseUrl: process.env.SDK_TEST_ENDPOINT});
const {data} = await listAvailableModelsApiV1ModelsGet({client, query: {scope: "catalog", limit: 1}, throwOnError: true});
assert.equal(data.length, 1);
assert.ok(data[0].id);
console.log(data[0].id);
JS
.venv/bin/python - >"$stage/python-result" <<'PY'
import os
import httpx2
from agentflow import Client
from agentflow.generated.models import ApiV1ModelsGetQueryScopeParameter

# Local Core uses its development identity. Explicit native auth sends no bearer.
with Client(base_url=os.environ["SDK_TEST_ENDPOINT"], auth=httpx2.Auth()) as client:
    models = client.meta.list_available_models_api_v1_models_get(scope=ApiV1ModelsGetQueryScopeParameter.catalog, limit=1)
    assert len(models.root) == 1
    print(models.root[0].id)
PY
diff -u "$stage/typescript-result" "$stage/python-result"
