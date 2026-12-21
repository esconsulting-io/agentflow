#!/usr/bin/env bash
set -euo pipefail
repo=$(pwd)
artifacts=$1
sdk_version=$(node -p 'require("./packages/sdk-ts/package.json").version')
cli_version=$(node -p 'require("./packages/cli/package.json").version')
consumer=$(mktemp -d)
trap 'rm -rf "$consumer"' EXIT
cd "$consumer"
echo '{"private":true}' > package.json
npm install --ignore-scripts --no-audit --no-fund "$artifacts/es-agentflow-sdk-$sdk_version.tgz" "$artifacts/es-agentflow-cli-$cli_version.tgz"
test "$(./node_modules/.bin/agentflow --version)" = "$cli_version"
AGENTFLOW_TEST_CLI="$consumer/node_modules/.bin/agentflow" node --test "$repo/packages/cli/test/installed.test.mjs"
cp "$repo/packages/sdk-ts/tests/client.test.mjs" .
node --test client.test.mjs
node --input-type=module <<'JS'
import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { createClient, listAgentsApiV1AgentsGet } from "@es-agentflow/sdk";
const require = createRequire(import.meta.url);
assert.equal(typeof require("@es-agentflow/sdk").createClient, "function");
const client = createClient({ baseUrl: "https://example.test", fetch(request) {
  assert.equal(request.method, "GET");
  assert.equal(new URL(request.url).pathname, "/api/v1/agents");
  return Promise.resolve(Response.json([]));
}});
assert.deepEqual((await listAgentsApiV1AgentsGet({ client })).data, []);
JS
