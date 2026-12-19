import assert from 'node:assert/strict';
import { test } from 'node:test';
import { createDemoSkillsRepository } from '../src/lib/demo-skills-repository.ts';
import { defaultDemoContext } from '../src/lib/demo-scope-directory.ts';

const row = { id: 'skill-fixture', name: 'fixture-skill', description: 'Fixture skill', source: 'User', available: false, tags: ['planning'], agents: ['MainAgent'] };

test('Skills catalog preserves unavailable records and agent search metadata from the external read', async t => {
  t.mock.method(globalThis, 'fetch', async () => new Response(JSON.stringify([row])));
  const records = await createDemoSkillsRepository(defaultDemoContext).list(new AbortController().signal);
  assert.equal(records.length, 1);
  assert.equal(records[0].available, false);
  assert.deepEqual(records[0].agents, ['MainAgent']);
  assert.equal(records[0].scopeLabel, 'Tenant default');
});

test('Skills catalog rejects malformed searchable agent references and provenance', async t => {
  let value: unknown = { ...row, agents: ['MainAgent', 12] };
  t.mock.method(globalThis, 'fetch', async () => new Response(JSON.stringify([value])));
  const repository = createDemoSkillsRepository(defaultDemoContext);
  await assert.rejects(repository.list(new AbortController().signal), /Invalid skill agent references/);
  value = { ...row, scopeLabel: {} };
  await assert.rejects(repository.list(new AbortController().signal), /Invalid skill scope label/);
});

test('Skills catalog does not return a delayed result after the owning request is aborted', async t => {
  let release!: (response: Response) => void;
  t.mock.method(globalThis, 'fetch', () => new Promise<Response>(resolve => { release = resolve; }));
  const controller = new AbortController();
  const result = createDemoSkillsRepository(defaultDemoContext).list(controller.signal);
  controller.abort();
  release(new Response(JSON.stringify([row])));
  await assert.rejects(result, { name: 'AbortError' });
});
