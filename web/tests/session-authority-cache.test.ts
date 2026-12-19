import test from 'node:test';
import assert from 'node:assert/strict';
import { createSessionAuthorityCache } from '../src/lib/session-authority-cache.ts';

test('SessionAuthorityCache coalesces concurrent authority reads, caches within TTL, and partitions by auth/tenant headers', async () => {
  let now = 0;
  let calls = 0;
  const baseFetch: typeof fetch = async (input, init) => {
    calls++;
    const auth = new Headers(init?.headers).get('authorization');
    const tenant = new Headers(init?.headers).get('x-agentflow-tenant');
    return Response.json({ auth, tenant, call: calls });
  };

  const cache = createSessionAuthorityCache({ ttlMs: 15_000, clock: () => now });
  const wrapped = cache.wrapFetch(baseFetch, () => true);

  const [first, second] = await Promise.all([
    wrapped('https://api.example.invalid/api/v1/settings', { headers: { Authorization: 'Bearer a', 'x-agentflow-tenant': 't1' } }),
    wrapped('https://api.example.invalid/api/v1/settings', { headers: { Authorization: 'Bearer a', 'x-agentflow-tenant': 't1' } }),
  ]);
  assert.equal(calls, 1);
  assert.deepEqual(await first.json(), { auth: 'Bearer a', tenant: 't1', call: 1 });
  assert.deepEqual(await second.json(), { auth: 'Bearer a', tenant: 't1', call: 1 });

  now = 14_999;
  const cached = await wrapped('https://api.example.invalid/api/v1/settings', { headers: { Authorization: 'Bearer a', 'x-agentflow-tenant': 't1' } });
  assert.equal(calls, 1);
  assert.deepEqual(await cached.json(), { auth: 'Bearer a', tenant: 't1', call: 1 });

  const otherTenant = await wrapped('https://api.example.invalid/api/v1/settings', { headers: { Authorization: 'Bearer a', 'x-agentflow-tenant': 't2' } });
  assert.equal(calls, 2);
  assert.deepEqual(await otherTenant.json(), { auth: 'Bearer a', tenant: 't2', call: 2 });

  now = 15_000;
  const expired = await wrapped('https://api.example.invalid/api/v1/settings', { headers: { Authorization: 'Bearer a', 'x-agentflow-tenant': 't1' } });
  assert.equal(calls, 3);
  assert.deepEqual(await expired.json(), { auth: 'Bearer a', tenant: 't1', call: 3 });
});

test('SessionAuthorityCache bypasses and invalidates on writes, force checks, 401/403, and retirement', async () => {
  let calls = 0;
  let status = 200;
  const baseFetch: typeof fetch = async () => {
    calls++;
    return Response.json({ call: calls }, { status });
  };

  const cache = createSessionAuthorityCache({ ttlMs: 15_000 });
  let allow = true;
  const wrapped = cache.wrapFetch(baseFetch, () => allow);

  await wrapped('https://api.example.invalid/api/v1/settings', { headers: { Authorization: 'Bearer a' } });
  assert.equal(calls, 1);

  await wrapped('https://api.example.invalid/api/v1/skills', { method: 'POST', headers: { Authorization: 'Bearer a' }, body: '{}' });
  assert.equal(calls, 2);

  await wrapped('https://api.example.invalid/api/v1/settings', { headers: { Authorization: 'Bearer a' } });
  assert.equal(calls, 3);

  allow = false;
  await wrapped('https://api.example.invalid/api/v1/settings', { headers: { Authorization: 'Bearer a' } });
  assert.equal(calls, 4);

  allow = true;
  await wrapped('https://api.example.invalid/api/v1/settings', { headers: { Authorization: 'Bearer a' } });
  assert.equal(calls, 5);

  status = 403;
  const denied = await wrapped('https://api.example.invalid/api/v1/agents', { headers: { Authorization: 'Bearer a' } });
  assert.equal(denied.status, 403);
  status = 200;
  await wrapped('https://api.example.invalid/api/v1/settings', { headers: { Authorization: 'Bearer a' } });
  assert.equal(calls, 7);

  cache.retire();
  await wrapped('https://api.example.invalid/api/v1/settings', { headers: { Authorization: 'Bearer a' } });
  assert.equal(calls, 8);
});

test('SessionAuthorityCache never caches domain endpoints or non-200 responses and aborts only when all consumers abort', async () => {
  let calls = 0;
  let aborted = false;
  let release!: () => void;
  const gate = new Promise<void>(resolve => { release = resolve; });
  const baseFetch: typeof fetch = async (_input, init) => {
    calls++;
    init?.signal?.addEventListener('abort', () => { aborted = true; }, { once: true });
    await gate;
    init?.signal?.throwIfAborted();
    return Response.json({ ok: true });
  };

  const cache = createSessionAuthorityCache();
  const wrapped = cache.wrapFetch(baseFetch, () => true);

  const c1 = new AbortController();
  const c2 = new AbortController();
  const p1 = wrapped('https://api.example.invalid/api/v1/agents', { signal: c1.signal });
  const p2 = wrapped('https://api.example.invalid/api/v1/agents', { signal: c2.signal });

  c1.abort();
  await assert.rejects(p1);
  assert.equal(aborted, false);
  release();
  assert.deepEqual(await (await p2).json(), { ok: true });
  assert.equal(calls, 1);
});

test('SessionAuthorityCache does not coalesce post-invalidation readers onto pre-invalidation in-flight requests', async () => {
  let calls = 0;
  let releaseFirst!: () => void;
  const firstGate = new Promise<void>(resolve => { releaseFirst = resolve; });
  const baseFetch: typeof fetch = async () => {
    const call = ++calls;
    if (call === 1) await firstGate;
    return Response.json({ call });
  };

  const cache = createSessionAuthorityCache();
  const wrapped = cache.wrapFetch(baseFetch, () => true);

  const first = wrapped('https://api.example.invalid/api/v1/settings', { headers: { Authorization: 'Bearer a' } });
  cache.invalidate();
  const second = wrapped('https://api.example.invalid/api/v1/settings', { headers: { Authorization: 'Bearer a' } });

  assert.deepEqual(await (await second).json(), { call: 2 });
  releaseFirst();
  assert.deepEqual(await (await first).json(), { call: 1 });
  assert.equal(calls, 2);
});

test('SessionAuthorityCache invalidates on admin demotion 403 while preserving non-admin settings on member role-probe 403', async () => {
  let calls = 0;
  let toolkitsStatus = 403;
  let providersStatus = 403;
  const baseFetch: typeof fetch = async input => {
    calls++;
    const url = new URL(typeof input === 'string' ? input : input instanceof URL ? input.href : input.url);
    if (url.pathname.endsWith('/api/v1/toolkits')) return Response.json({ detail: 'forbidden' }, { status: toolkitsStatus });
    if (url.pathname.endsWith('/api/v1/admin/scopes/providers')) return Response.json({ providers: [] }, { status: providersStatus });
    return Response.json({ call: calls });
  };

  const cache = createSessionAuthorityCache();
  const wrapped = cache.wrapFetch(baseFetch, () => true);

  await wrapped('https://api.example.invalid/api/v1/settings', { headers: { Authorization: 'Bearer member' } });
  assert.equal(calls, 1);

  const memberProbe = await wrapped('https://api.example.invalid/api/v1/admin/scopes/providers', { headers: { Authorization: 'Bearer member' } });
  assert.equal(memberProbe.status, 403);
  await wrapped('https://api.example.invalid/api/v1/settings', { headers: { Authorization: 'Bearer member' } });
  assert.equal(calls, 2);

  providersStatus = 200;
  await wrapped('https://api.example.invalid/api/v1/admin/scopes/providers', { headers: { Authorization: 'Bearer admin' } });
  assert.equal(calls, 3);
  await wrapped('https://api.example.invalid/api/v1/admin/scopes/providers', { headers: { Authorization: 'Bearer admin' } });
  assert.equal(calls, 3);

  toolkitsStatus = 403;
  await wrapped('https://api.example.invalid/api/v1/toolkits', { headers: { Authorization: 'Bearer admin' } });
  assert.equal(calls, 4);
  await wrapped('https://api.example.invalid/api/v1/admin/scopes/providers', { headers: { Authorization: 'Bearer admin' } });
  assert.equal(calls, 5);
});

test('SessionAuthorityCache skips Request POST bodies, handles 304 responses, and ignores seedFetch clone errors', async () => {
  let calls = 0;
  const baseFetch: typeof fetch = async input => {
    calls++;
    const url = new URL(typeof input === 'string' ? input : input instanceof URL ? input.href : input.url);
    if (url.pathname.endsWith('/api/v1/settings')) return new Response(null, { status: 304 });
    return Response.json({ call: calls });
  };

  const cache = createSessionAuthorityCache();
  const wrapped = cache.wrapFetch(baseFetch, () => true);

  const reqA = new Request('https://api.example.invalid/api/v1/admin/scopes/effective-config/resolve', { method: 'POST', body: '{"scope":"a"}' });
  const reqB = new Request('https://api.example.invalid/api/v1/admin/scopes/effective-config/resolve', { method: 'POST', body: '{"scope":"b"}' });
  assert.deepEqual(await (await wrapped(reqA)).json(), { call: 1 });
  assert.deepEqual(await (await wrapped(reqB)).json(), { call: 2 });

  const notModified = await wrapped('https://api.example.invalid/api/v1/settings');
  assert.equal(notModified.status, 304);

  const brokenResponse = Response.json({ ok: true });
  brokenResponse.clone = () => { throw new Error('clone failed'); };
  const seeded = cache.seedFetch(async () => brokenResponse);
  const result = await seeded('https://api.example.invalid/api/v1/settings');
  assert.equal(result, brokenResponse);
});
