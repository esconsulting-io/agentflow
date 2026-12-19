import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { unprotectedPaths } from '../scripts/ci/access-closed.mjs';
import { webChatConfig, webDevConfig } from '../scripts/ci/deploy-config.mjs';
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

const chatEnvironment = {
  WEB_CHAT_WORKER_ORIGIN: 'https://chat.example.com', WEB_CHAT_NOTICE: 'Other people can read this chat.',
  AGENTFLOW_API_URL: 'https://api.example.com', AGENTFLOW_SCOPES: 'agentflow:conversations',
};
const chatAuth0 = {
  ...chatEnvironment, AUTH_PROVIDER: 'auth0', AUTH0_DOMAIN: 'login.example.com', AUTH0_AUDIENCE: 'https://api.example.com', AUTH0_CLIENT_ID: 'chat-client',
};
const chatOidc = { ...chatEnvironment, AUTH_PROVIDER: 'oidc', OIDC_ISSUER: 'https://core.example.com/', OIDC_CLIENT_ID: 'chat-client', OIDC_PROVIDER: 'own' };

test('the chat site has its own Worker and hostname and cannot switch tenants, with either sign-in provider', async () => {
  const config = webChatConfig(built, chatAuth0);
  assert.equal(config.name, 'agentflow-web-chat');
  assert.equal(config.workers_dev, false);
  assert.equal(config.preview_urls, false);
  assert.deepEqual(config.routes, [{ pattern: 'chat.example.com', custom_domain: true }]);
  const read = async (vars: object) => (await worker.fetch(new Request('https://chat.example.com/api/runtime-config'), vars)).json();
  const runtime = await read(config.vars);
  assert.equal(runtime.mode, 'live');
  assert.equal(runtime.app.notice, chatEnvironment.WEB_CHAT_NOTICE);
  assert.deepEqual(runtime.agentflow, { enabled: true, proxyPath: '/api/agentflow', scopes: ['agentflow:conversations'], workspace: 'chat' });
  const unset = { AUTH0_DOMAIN: '', AUTH0_AUDIENCE: '', AUTH0_CLIENT_ID: '', OIDC_AUDIENCE: '' };
  const oidc = await read(webChatConfig(built, { ...unset, ...chatOidc }).vars);
  assert.equal(oidc.mode, 'live');
  assert.deepEqual(oidc.auth.oidc, { issuer: chatOidc.OIDC_ISSUER, clientId: 'chat-client', audience: null, provider: 'own' });
});

test('the chat site never asks for a tenant-admin scope', () => {
  for (const scope of ['agentflow:admin', 'agentflow:*', '*', 'openid,agentflow:admin:*']) {
    assert.throws(() => webChatConfig(built, { ...chatOidc, AGENTFLOW_SCOPES: `agentflow:conversations ${scope}` }), /environment: AGENTFLOW_SCOPES\.$/, scope);
  }
});

test('a missing or malformed deployment variable stops the deployment and is named', () => {
  for (const [configure, variables] of [[webDevConfig, environment], [webChatConfig, chatAuth0], [webChatConfig, chatOidc]] as const) {
    for (const name of Object.keys(variables)) {
      for (const value of [undefined, '', ...(name === 'WEB_CHAT_NOTICE' ? ['two\nlines'] : name === 'AGENTFLOW_SCOPES' ? [] : ['bad value'])]) {
        assert.throws(() => configure(built, { ...variables, [name]: value }),
          error => error instanceof Error && error.message.endsWith(`environment: ${name}.`));
      }
    }
  }
});

test('a closed site counts as protected only when Cloudflare Access answers for every path', async () => {
  const access = Response.redirect('https://team.cloudflareaccess.com/cdn-cgi/access/login/chat.example.com');
  const check = (answer: (path: string) => Response) => unprotectedPaths('https://chat.example.com', {
    request: async input => answer(new URL(String(input)).pathname), attempts: 1,
  });
  assert.deepEqual(await check(() => access), []);
  assert.deepEqual(await check(path => path === '/' ? access : new Response('app')), ['/api/runtime-config (200)', '/assets/closed-site-check.js (200)']);
  for (const other of ['https://login.example.com/', 'https://cloudflareaccess.com.example.com/']) {
    assert.equal((await check(() => Response.redirect(other))).length, 3);
  }
  assert.equal((await check(() => { throw new TypeError('fetch failed'); })).length, 3);
});

test('a closed site is checked again until Cloudflare Access answers', async () => {
  let calls = 0;
  const open = await unprotectedPaths('https://chat.example.com', {
    request: async () => ++calls <= 3 ? new Response(null, { status: 503 }) : Response.redirect('https://team.cloudflareaccess.com/login'),
    attempts: 2, delay: 0,
  });
  assert.deepEqual(open, []);
});
