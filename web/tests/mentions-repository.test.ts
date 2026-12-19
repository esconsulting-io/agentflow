import { test } from 'node:test';
import assert from 'node:assert/strict';
import { effectScope, nextTick, shallowRef } from 'vue';
import { parseMentionTypes, parseMentionProviders, parseMentionsHost, visibleMentionTypes } from '../src/lib/mentions-repository.ts';
import type { MentionsRepository, MentionTypeSummary } from '../src/lib/mentions-repository.ts';
import { useMentionsWorkspace } from '../src/lib/mentions-workspace.ts';

const raw = (id: string, provider_key = 'manual') => ({ id, key: id, label: id, trigger: '@', provider_key, is_enabled: false });
const row = (id: string) => parseMentionTypes([raw(id)])[0];

test('Mentions rejects malformed and duplicate response identities without treating them as empty inventories', () => {
  for (const value of [{}, [null], [raw('a'), raw('a')], [{ ...raw('a'), trigger: '$' }], [{ ...raw('a'), is_enabled: 'false' }]]) assert.throws(() => parseMentionTypes(value));
  assert.deepEqual(parseMentionTypes([]), []);
  const result = parseMentionTypes([{ ...raw('a'), label: null, description: null }])[0];
  assert.equal(result.label, 'a'); assert.equal(result.description, ''); assert.equal(result.enabled, false);
  assert.throws(() => parseMentionProviders([{ key: 'x', label: 'One' }, { key: 'x', label: 'Two' }]));
  assert.throws(() => parseMentionsHost({ state: 'ready', canManageTenant: 'true' }));
  assert.equal(parseMentionsHost({ state: 'ready', canManageTenant: null }).canManageTenant, null);
});

test('Mentions searches source keys and sorts displayed provider labels without mutating saved ordering', () => {
  const records = parseMentionTypes([raw('Alpha', 'a'), raw('Bravo', 'b')]);
  const providers = [{ key: 'a', label: 'Zulu' }, { key: 'b', label: 'Alpha' }];
  assert.deepEqual(visibleMentionTypes(records, providers, '', { field: 'provider', direction: 'asc' }).map(r => r.id), ['Bravo', 'Alpha']);
  assert.deepEqual(visibleMentionTypes(records, providers, '  BRAVO ', null).map(r => r.id), ['Bravo']);
  assert.deepEqual(visibleMentionTypes(records, providers, 'Zulu', null), []);
  assert.deepEqual(records.map(r => r.id), ['Alpha', 'Bravo']);
});

function repository(key: string, list: MentionsRepository['list']): MentionsRepository {
  return { mode: 'preview', contextKey: key, async host() { return { state: 'ready', canManageTenant: true }; }, list, async providers() { return []; }, async retrieve() { throw new Error('No saved detail configured.'); } };
}
const flush = async () => { await nextTick(); await nextTick(); };

test('Mentions scope disposal and context replacement suppress old reads even if the boundary ignores abort', async () => {
  let release!: (rows: MentionTypeSummary[]) => void, oldSignal!: AbortSignal;
  const waiting = new Promise<MentionTypeSummary[]>(resolve => { release = resolve; });
  const a = repository('a', async (_options, signal) => { oldSignal = signal; return waiting; });
  const b = repository('b', async () => [row('B')]);
  const owner = shallowRef(a), scope = effectScope();
  const state = scope.run(() => useMentionsWorkspace(() => owner.value, () => true))!;
  await flush(); assert.equal(state.state.value, 'loading');
  owner.value = b; await flush();
  assert.equal(oldSignal.aborted, true); assert.equal(state.records.value[0].id, 'B');
  release([row('A')]); await flush();
  assert.equal(state.records.value[0].id, 'B'); scope.stop();
});

test('Mentions host gate prevents reads, and provider recovery leaves loaded inventory intact', async () => {
  let listCalls = 0, failProvider = true;
  const api = repository('a', async () => { listCalls++; return [row('A')]; });
  api.host = async () => ({ state: 'target-selection', canManageTenant: null });
  api.providers = async () => { if (failProvider) throw new Error('Provider unavailable'); return [{ key: 'manual', label: 'Manual choices' }]; };
  const scope = effectScope(), state = scope.run(() => useMentionsWorkspace(() => api, () => true))!;
  await flush(); assert.equal(listCalls, 0);
  api.host = async () => ({ state: 'ready', canManageTenant: true });
  await state.loadHost(); await flush();
  assert.equal(state.state.value, 'ready'); assert.equal(state.providerState.value, 'error');
  failProvider = false; await state.loadProviders();
  assert.equal(listCalls, 1); assert.equal(state.providerState.value, 'ready'); assert.equal(state.records.value[0].id, 'A');
  scope.stop();
});
