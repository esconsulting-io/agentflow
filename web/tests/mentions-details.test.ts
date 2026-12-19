import { test } from 'node:test';
import assert from 'node:assert/strict';
import { effectScope, nextTick } from 'vue';
import { parseMentionDetail, parseMentionTypes } from '../src/lib/mentions-repository.ts';
import type { MentionsCompanionView, MentionsRepository, MentionTypeDetail } from '../src/lib/mentions-repository.ts';
import { useMentionsWorkspace } from '../src/lib/mentions-workspace.ts';
import { mentionPreview, mentionSchemaFields, mentionHoverPreview, mentionPreviewUrl } from '../src/lib/mentions-preview.ts';

const raw = (id: string, key = id) => ({ id, key, label: key, trigger: '@', is_enabled: true, source_config: { nested: { enabled: true } }, display_config: {}, drawer_config: {}, hover_config: {}, enrichment_config: {}, ref_config: {} });
const detail = (id: string) => parseMentionDetail(raw(id), id);
const flush = async () => { await nextTick(); await nextTick(); };
function deferred<T>() { let resolve!: (value: T) => void; const promise = new Promise<T>(done => { resolve = done; }); return { promise, resolve }; }
function repo(retrieve: MentionsRepository['retrieve']): MentionsRepository {
  return { mode: 'preview', contextKey: 'context-A', async host() { return { state: 'ready', canManageTenant: true }; },
    async list() { return parseMentionTypes([raw('A'), raw('B')]); }, async providers() { return []; }, retrieve };
}

test('saved-detail boundary rejects wrong identity or malformed configuration and keeps an independent config snapshot', () => {
  assert.throws(() => parseMentionDetail(raw('B'), 'A'));
  assert.throws(() => parseMentionDetail({ ...raw('A'), source_config: [] }, 'A'));
  const input = raw('A'), parsed = parseMentionDetail(input, 'A');
  input.source_config.nested.enabled = false;
  assert.deepEqual(parsed.sourceConfig, { nested: { enabled: true } });
  const omitted = parseMentionDetail({ ...raw('A'), source_config: undefined }, 'A');
  assert.equal(omitted.sourceConfigAvailable, false);
});

test('selected detail suppresses old results and wrong IDs while retaining collection context through close', async () => {
  const pending = deferred<MentionTypeDetail>(), scope = effectScope();
  const api = repo(async id => id === 'A' ? pending.promise : detail('B'));
  const state = scope.run(() => useMentionsWorkspace(() => api, () => true))!;
  await flush(); state.query.value = 'A'; state.sort.value = { field: 'label', direction: 'desc' };
  state.select(state.records.value[0]); await flush();
  assert.equal(state.companion.value?.state, 'loading'); assert.equal(state.companion.value?.detail, null);
  state.select(state.records.value[1]); await flush();
  assert.equal((state.companion.value as MentionsCompanionView | null)?.detail?.id, 'B');
  pending.resolve(detail('A')); await flush(); assert.equal((state.companion.value as MentionsCompanionView | null)?.detail?.id, 'B');
  state.closeDetail(); assert.equal(state.panelOpen.value, false); assert.equal(state.companion.value?.id, 'B');
  state.afterDetailClose(); assert.equal(state.companion.value, null);
  assert.equal(state.query.value, 'A'); assert.deepEqual(state.sort.value, { field: 'label', direction: 'desc' });
  api.retrieve = async () => detail('B'); state.select(state.records.value[0]); await flush();
  assert.equal(state.detailState.value, 'error'); assert.equal((state.companion.value as MentionsCompanionView | null)?.detail, null);
  scope.stop();
});

test('read-only provider schema distinguishes missing required/optional values from zero/false and serializes objects', () => {
  const saved = detail('A'); saved.sourceConfig = { amount: 0, enabled: false, nested: { active: true } };
  const provider = { key: 'provider', label: 'Provider', configSchema: { properties: { amount: { type: 'number' }, enabled: { type: 'boolean' }, nested: { type: 'object' }, required_missing: { type: 'string' }, optional_missing: {} }, required: ['required_missing'] } };
  assert.deepEqual(mentionSchemaFields(saved, provider).map(field => [field.value, field.type]), [['0', 'number'], ['false', 'boolean'], ['{"active":true}', 'object'], ['Required', 'string'], ['Not set', 'any']]);
});

test('illustrative preview separates definition and option identities, honors configured text and preserves source fallback families', () => {
  const saved = detail('A'); saved.key = 'priority'; saved.label = '<script>text only</script>';
  assert.deepEqual(mentionPreview(saved), { name: '<script>text only</script>', optionId: 'preview_priority', type: 'priority', typeId: 'A', typeKey: 'priority', system: 'dynamic', hover: null });
  saved.displayConfig = { hover_preview: { title: 'Configured', detail_rows: [{ label: 'Count', value: '0' }, { label: '', value: 'omit' }] } };
  assert.equal(mentionHoverPreview(saved)?.title, 'Configured'); assert.equal(mentionHoverPreview(saved)?.detailRows?.length, 1);
  saved.displayConfig = {};
  for (const key of ['account', 'contact', 'opportunity', 'meeting', 'email', 'email_thread', 'file', 'knowledge_base', 'web']) {
    saved.key = key; assert.ok(mentionHoverPreview(saved)?.title);
  }
  saved.key = 'arbitrary'; saved.drawerType = 'web_record'; assert.equal(mentionHoverPreview(saved)?.kind, 'web');
  saved.isSystem = true; assert.equal(mentionPreview(saved).typeId, undefined);
  assert.equal(mentionPreviewUrl('javascript:alert(1)'), undefined);
  assert.equal(mentionPreviewUrl('https://example.com/research'), 'https://example.com/research');
});
