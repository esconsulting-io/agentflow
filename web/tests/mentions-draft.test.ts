import { test } from 'node:test';
import assert from 'node:assert/strict';
import { parseMentionDetail } from '../src/lib/mentions-repository.ts';
import { buildMentionDraft, buildMentionSaveInput, createMentionChoice, mentionDraftDirty, mentionDraftErrors, moveMentionChoice } from '../src/lib/mentions-draft.ts';
const saved = (extra = {}) => parseMentionDetail({ id: 'A', key: 'priority', label: 'Priority', trigger: '@', provider_key: 'static',
  source_config: { options: [{ id: 'low', name: 'Low', subtitle: 'This week' }, { id: 'high', name: 'High' }], opaque: { keep: true } },
  display_config: { title: { path: 'name' } }, hover_config: { unknown: ['retained'] }, enrichment_config: { enabled: false },
  drawer_config: { kind: 'none' }, ...extra }, 'A');

test('local draft clones hidden provider configuration; mapping trims metadata and excludes immutable key and availability writes', () => {
  const record = saved({ provider_key: 'crm', source_config: { nested: { object: 'cases', limit: 0 } } }), draft = buildMentionDraft(record);
  draft.label = 'Cases'; draft.description = '  Helpful context  '; draft.icon = 'calendar'; draft.iconColor = 'amber';
  const result = buildMentionSaveInput(draft);
  assert.equal(result.description, 'Helpful context'); assert.equal(result.label, 'Cases'); assert.equal(result.icon, 'calendar'); assert.equal(result.icon_color, 'amber');
  assert.equal('key' in result, false); assert.equal('is_enabled' in result, false);
  assert.equal(result.provider_key, 'crm');
  assert.deepEqual(result.source_config, { nested: { object: 'cases', limit: 0 } });
  assert.deepEqual(result.display_config, record.displayConfig); assert.deepEqual(result.hover_config, record.hoverConfig); assert.deepEqual(result.enrichment_config, record.enrichmentConfig);
  (result.source_config as {nested:{object:string}}).nested.object = 'changed';
  assert.deepEqual(draft.sourceConfig, { nested: { object: 'cases', limit: 0 } });
  (draft.displayConfig.title as {path:string}).path = 'changed'; assert.deepEqual(record.displayConfig, { title: { path: 'name' } });
});
test('custom drawer stays intact for metadata edits, and an explicit supported action replaces it', () => {
  for (const kind of ['record', 'metadata_panel']) {
    const drawer = { kind, nested: { limit: 0, extra: false } }, baseline = buildMentionDraft(saved({ drawer_config: drawer }));
    const draft = structuredClone(baseline); draft.description = 'Changed'; assert.deepEqual(buildMentionSaveInput(draft).drawer_config, drawer);
    draft.drawerEdited = true; assert.deepEqual(buildMentionSaveInput(draft).drawer_config, { kind: 'none' });
    draft.clickAction = 'url_template'; draft.clickUrlTemplate = ' /cases/{id} ';
    assert.deepEqual(buildMentionSaveInput(draft).drawer_config, { kind: 'url_template', url_template: '/cases/{id}' });
    assert.deepEqual(baseline.drawerConfig, drawer);
  }
});
test('validation rejects destructive filtering of mixed invalid choices while allowing an intentional empty placeholder', () => {
  const draft = buildMentionDraft(saved()); draft.choices.push(createMentionChoice());
  assert.deepEqual(mentionDraftErrors(draft), {}); assert.equal((buildMentionSaveInput(draft).source_config.options as unknown[]).length, 2);
  for (const patch of [{name:' High'}, {name:'High ',subtitle:''}, {name:'High',subtitle:' soon '}, {name:'',subtitle:'orphan'}, {name:' ',subtitle:''}]) {
    draft.choices[1] = { id: 'high', subtitle: '', ...patch };
    assert.ok(Object.keys(mentionDraftErrors(draft)).some(key => key.startsWith('choice:high:')));
    assert.throws(() => buildMentionSaveInput(draft));
  }
  draft.choices = [createMentionChoice()]; assert.equal(mentionDraftErrors(draft).choices, 'Enter at least one valid choice.');
});
test('source field validation covers exact label whitespace, saved key, unsupported trigger and the source URL-prefix contract', () => {
  const draft = buildMentionDraft(saved());
  for (const label of ['', ' Leading', 'Trailing ']) { draft.label = label; assert.ok(mentionDraftErrors(draft).label); }
  draft.label = '優先度'; assert.equal(mentionDraftErrors(draft).label, undefined);
  for (const key of ['9bad', 'Upper', 'bad-key', '']) { draft.key = key; assert.ok(mentionDraftErrors(draft).key); }
  draft.key = 'priority'; draft.trigger = '$'; assert.ok(mentionDraftErrors(draft).trigger);
  draft.trigger = '/'; draft.clickAction = 'url_template'; draft.drawerEdited = true;
  for (const url of ['', 'http://host', 'javascript:alert(1)']) { draft.clickUrlTemplate = url; assert.ok(mentionDraftErrors(draft).link); }
  for (const url of [' https://example.invalid/{id} ', '/cases/{name}', '//example.invalid/{id}']) { draft.clickUrlTemplate = url; assert.equal(mentionDraftErrors(draft).link, undefined); }
  draft.sourceConfigAvailable = false; assert.ok(mentionDraftErrors(draft).source); assert.throws(() => buildMentionSaveInput(draft));
});
test('stable choice operations preserve identity/secondary text, guard boundaries and serialize ordered named rows', () => {
  const draft = buildMentionDraft(saved()), original = structuredClone(draft.choices);
  draft.choices = moveMentionChoice(draft.choices, 'high', -1);
  assert.deepEqual(draft.choices.map(c => c.id), ['high', 'low']); assert.equal(draft.choices[1]!.subtitle, 'This week');
  assert.deepEqual(moveMentionChoice(draft.choices, 'high', -1), draft.choices);
  assert.deepEqual(moveMentionChoice(draft.choices, 'missing', 1), draft.choices);
  const added = createMentionChoice(); assert.ok(added.id); assert.equal(added.name, '');
  added.name = 'High'; draft.choices.push(added);
  const input = buildMentionSaveInput(draft); assert.deepEqual((input.source_config.options as {id:string}[]).map(c => c.id), ['high', 'low', added.id]);
  assert.deepEqual(original.map(c => c.id), ['low', 'high']); assert.deepEqual(input.source_config.opaque, { keep: true });
});
test('dirty comparison clears on manual reversion and a fresh baseline clone retains exact confirmed values', () => {
  const baseline = buildMentionDraft(saved()), draft = structuredClone(baseline);
  assert.equal(mentionDraftDirty(draft, baseline), false); draft.label = 'Edited'; assert.equal(mentionDraftDirty(draft, baseline), true);
  draft.label = baseline.label; assert.equal(mentionDraftDirty(draft, baseline), false);
  draft.drawerEdited = true; draft.clickAction = 'url_template'; draft.clickUrlTemplate = '/cases/{id}'; assert.equal(mentionDraftDirty(draft, baseline), true);
  draft.clickAction = 'none'; assert.equal(mentionDraftDirty(draft, baseline), false);
  draft.choices = moveMentionChoice(draft.choices, 'high', -1); assert.equal(mentionDraftDirty(draft, baseline), true);
  draft.choices = moveMentionChoice(draft.choices, 'high', 1); assert.equal(mentionDraftDirty(draft, baseline), false);
});
test('manual link reversion restores the exact saved drawer including opaque properties', () => {
  const drawer = { kind: 'url_template', url_template: ' /cases/{id} ', extra: { retained: true } };
  const baseline = buildMentionDraft(saved({ drawer_config: drawer })), draft = structuredClone(baseline);
  draft.drawerEdited = true; draft.clickUrlTemplate = '/other/{id}'; assert.equal(mentionDraftDirty(draft, baseline), true);
  draft.clickUrlTemplate = baseline.clickUrlTemplate;
  assert.equal(mentionDraftDirty(draft, baseline), false);
  assert.deepEqual(buildMentionSaveInput(draft).drawer_config, drawer);
});
