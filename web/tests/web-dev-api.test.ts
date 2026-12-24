import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { checkWebDevApi } from '../scripts/ci/web-dev-api.mjs';

test('web-dev rejects an older agent catalog or incompatible detail response before publication', () => {
  const api = JSON.parse(readFileSync(new URL('../../contracts/openapi/agentflow.openapi.json', import.meta.url), 'utf8'));
  for (const path of ['access/tenants', 'access/scope-grants', 'products', 'scopes']) {
    api.paths[`/api/v1/standalone/${path}`] = { get: {} };
  }
  checkWebDevApi(api);
  const { AgentSummary, AgentDetail } = api.components.schemas;
  AgentSummary.properties.retrieval_mode = { type: 'string' };
  assert.throws(() => checkWebDevApi(api), /AgentSummary: unsupported \[retrieval_mode\]/);
  delete AgentSummary.properties.retrieval_mode;
  delete AgentDetail.properties.revision;
  assert.throws(() => checkWebDevApi(api), /AgentDetail: .*missing required \[revision\]/);
});
