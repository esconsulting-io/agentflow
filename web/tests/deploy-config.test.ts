import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { webDevConfig } from '../scripts/ci/deploy-config.mjs';
import worker from '../src/worker.ts';

const built = JSON.parse(readFileSync(new URL('../wrangler.jsonc', import.meta.url), 'utf8'));
const environment = {
  WEB_DEV_WORKER_ORIGIN: 'https://web.dev.example.com', AGENTFLOW_API_URL: 'https://api.example.com',
  AUTH0_DOMAIN: 'login.example.com', AUTH0_AUDIENCE: 'https://api.example.com', AUTH0_CLIENT_ID: 'client',
  AUTH_CLAIM_NAMESPACE: 'https://tokens.example.com/',
};

test('the generic build becomes a live tenant-switching Worker on only the configured hostname', async () => {
  const config = webDevConfig(built, environment);
  assert.equal(config.name, 'agentflow-web-dev');
  assert.equal(config.workers_dev, false);
  assert.equal(config.preview_urls, false);
  assert.deepEqual(config.routes, [{ pattern: 'web.dev.example.com', custom_domain: true }]);
  const runtime = await (await worker.fetch(new Request('https://web.dev.example.com/api/runtime-config'), config.vars)).json();
  assert.equal(runtime.mode, 'live');
  assert.equal(runtime.agentflow.tenantSwitching, true);
  assert.equal(runtime.auth.claimNamespace, environment.AUTH_CLAIM_NAMESPACE);
});

test('a missing or malformed deployment variable stops the deployment and is named', () => {
  for (const name of Object.keys(environment)) {
    for (const value of [undefined, '', 'bad value']) {
      assert.throws(() => webDevConfig(built, { ...environment, [name]: value }),
        error => error instanceof Error && error.message.endsWith(`environment: ${name}.`));
    }
  }
});
