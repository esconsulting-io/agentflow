import assert from 'node:assert/strict';
import test from 'node:test';
import { createWarmFlight } from '../src/lib/in-flight-warmup.ts';

test('WarmFlight adopts an in-flight warm-up without duplicating work', async () => {
  const flight = createWarmFlight<string>();
  let calls = 0;
  let resolveRun!: (value: string) => void;

  flight.start(
    () =>
      new Promise<string>(resolve => {
        calls++;
        resolveRun = resolve;
      }),
  );
  flight.start(async () => {
    calls++;
    return 'duplicate';
  });

  const controller = new AbortController();
  const adopted = flight.adopt(controller.signal);
  assert.notEqual(adopted, null);
  await Promise.resolve();
  resolveRun('warm-result');
  assert.equal(await adopted, 'warm-result');
  assert.equal(calls, 1);
  assert.equal(flight.adopt(controller.signal), null);
});

test('WarmFlight aborts underlying work only when all adopted consumers abort or cancel is called', async () => {
  const flight = createWarmFlight<string>();
  let innerSignal!: AbortSignal;

  flight.start(
    signal =>
      new Promise<string>((_resolve, reject) => {
        innerSignal = signal;
        signal.addEventListener('abort', () => reject(signal.reason), { once: true });
      }),
  );

  const first = new AbortController();
  const second = new AbortController();
  const p1 = flight.adopt(first.signal)!;
  const p2 = flight.adopt(second.signal)!;

  await Promise.resolve();
  first.abort(new Error('first cancelled'));
  await assert.rejects(p1, /first cancelled/);
  assert.equal(innerSignal.aborted, false);

  second.abort(new Error('second cancelled'));
  await assert.rejects(p2, /second cancelled/);
  assert.equal(innerSignal.aborted, true);
  assert.equal(flight.adopt(new AbortController().signal), null);
});

test('WarmFlight cancel aborts an active un-adopted warm-up', async () => {
  const flight = createWarmFlight<string>();
  let innerSignal!: AbortSignal;

  flight.start(
    signal =>
      new Promise<string>((_resolve, reject) => {
        innerSignal = signal;
        signal.addEventListener('abort', () => reject(signal.reason), { once: true });
      }),
  );

  await Promise.resolve();
  assert.equal(innerSignal.aborted, false);
  flight.cancel();
  assert.equal(innerSignal.aborted, true);
  assert.equal(flight.adopt(new AbortController().signal), null);
});

import { fixtureSession } from "./fixtures/workspace-session.ts";
import { createSdkSkillsRepository } from '../src/lib/sdk-skills-repository.ts';
import { createSdkToolsRepository } from '../src/lib/sdk-tools-repository.ts';
import { createSdkArtifactsRepository } from '../src/lib/sdk-artifacts-repository.ts';
import { artifactsContextKey } from '../src/lib/artifacts.ts';
import { createSdkUsageRepository } from '../src/lib/sdk-usage-repository.ts';
import { createSessionAuthorityCache } from '../src/lib/session-authority-cache.ts';
import { sdkSkillsApi } from './fixtures/sdk-skills-api.ts';
import { sdkToolsApi } from './fixtures/sdk-tools-api.ts';
import { sdkArtifactsApi } from './fixtures/sdk-artifacts-api.ts';
import { sdkUsageApi } from './fixtures/sdk-usage-api.ts';

test('Skills, Tools, Artifacts, and Usage warmUp completes and adopts mid-flight without self-aborting', async () => {
  const authorityCache = createSessionAuthorityCache();

  const skillsWire = sdkSkillsApi();
  const skillsContext = { provider: skillsWire.base.core.scopeProviders[0]!, path: null };
  const skillsClient = fixtureSession({
    endpoint: 'https://sdk.example.invalid',
    strategy: { headers: async () => ({ Authorization: 'Bearer warm-skills' }), refresh: async () => {} }
  });
  const skillsRepo = createSdkSkillsRepository({ client: skillsClient, session: skillsClient, context: skillsContext, fetch: skillsWire.fetcher, authorityCache });
  skillsRepo.warmUp!();
  const skillsOpen = await skillsRepo.openWorkspace!(new AbortController().signal);
  assert.equal(skillsOpen.access.state, 'ready');
  assert.ok(skillsOpen.rows && skillsOpen.rows.length > 0);
  assert.equal(skillsWire.calls.filter(c => c.path === '/api/v1/skills').length, 1);

  const toolsWire = sdkToolsApi();
  const toolsContext = { provider: toolsWire.core.scopeProviders[0]!, path: null };
  const toolsClient = fixtureSession({
    endpoint: 'https://sdk.example.invalid',
    strategy: { headers: async () => ({ Authorization: 'Bearer warm-tools' }), refresh: async () => {} }
  });
  const toolsRepo = createSdkToolsRepository({ client: toolsClient, context: toolsContext, fetch: toolsWire.fetcher, authorityCache });
  toolsRepo.warmUp!('tools');
  const toolsOpen = await toolsRepo.hostAndList!(toolsContext, 'tools', new AbortController().signal);
  assert.equal(toolsOpen.host.state, 'ready');
  assert.ok(toolsOpen.rows && toolsOpen.rows.length > 0);
  assert.equal(toolsWire.calls.filter(c => c.path === '/api/v1/tools').length, 1);

  const artifactsWire = sdkArtifactsApi();
  artifactsWire.base.identity.admin = false;
  const artifactsContext = { provider: artifactsWire.base.core.scopeProviders[0]!, path: null };
  const artifactsKey = artifactsContextKey(artifactsContext);
  const artifactsClient = fixtureSession({
    endpoint: 'https://sdk.example.invalid',
    strategy: { headers: async () => ({ Authorization: 'Bearer warm-artifacts-member' }), refresh: async () => {} }
  });
  const artifactsRepo = createSdkArtifactsRepository({ client: artifactsClient, context: artifactsContext, fetch: artifactsWire.fetcher, authorityCache });
  artifactsRepo.warmUp!();
  const artifactsOpen = await artifactsRepo.hostAndTypes!(artifactsKey, new AbortController().signal);
  assert.equal(artifactsOpen.host.state, 'ready');
  assert.equal(artifactsOpen.host.canManage, false);
  assert.ok(artifactsOpen.types && artifactsOpen.types.length > 0);
  assert.equal(artifactsWire.calls.filter(c => c.path === '/api/v1/artifact-types').length, 1);

  const usageWire = sdkUsageApi();
  let failUsageSettings = true;
  const usageFetch: typeof fetch = (input, init) => {
    const url = new URL(typeof input === 'string' ? input : input instanceof URL ? input.href : input.url);
    if (failUsageSettings && url.pathname.endsWith('/api/v1/settings')) {
      return Promise.resolve(Response.json({ detail: 'error' }, { status: 500 }));
    }
    return usageWire.fetcher(input, init);
  };
  const usageRepo = createSdkUsageRepository({ client: usageWire.original, context: usageWire.context, fetch: usageFetch, authorityCache });
  const failedHost = await usageRepo.host(new AbortController().signal);
  assert.equal(failedHost.state, 'verification-error');
  failUsageSettings = false;

  usageRepo.warmUp!();
  const usageOpen = await usageRepo.hostAndInitial!('30d', new AbortController().signal);
  assert.equal(usageOpen.host.state, 'ready');
  assert.equal(usageOpen.host.canManageTenant, true);
  assert.ok(usageOpen.metrics);
  assert.equal(usageWire.calls.filter(c => c.path.endsWith('/metrics')).length, 1);
});
