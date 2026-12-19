import assert from 'node:assert/strict';
import { test } from 'node:test';
import { recordIconSource, resolveRecordIcon } from '../src/lib/record-icons.ts';

function outlineIcon(...args: Parameters<typeof resolveRecordIcon>) {
  const graphic = resolveRecordIcon(...args);
  assert(graphic.kind === 'outline');
  return graphic;
}

test('saved SDK icon names and display overrides retain their meaning', () => {
  assert.equal(resolveRecordIcon({ icon: 'group' }).kind, 'outline');
  assert.equal(outlineIcon({ icon: 'group' }).name, 'users');
  assert.equal(outlineIcon({ icon: 'agent', iconDisplay: 'calendar' }).name, 'calendar');
  assert.equal(outlineIcon({ icon: 'ai-sparkle' }).name, 'sparkles');
  assert.equal(outlineIcon({ icon: 'keyword-tag' }).name, 'tag');
  assert.equal(outlineIcon({ icon: 'task' }).name, 'checkbox');
  assert.equal(recordIconSource({ icon: 'calendar' }).kind, 'symbol');
});

test('emoji and images are resolved without interpreting saved values as markup', () => {
  assert.deepEqual(resolveRecordIcon({ icon: 'robot', iconDisplay: '🧑🏽‍💻' }), { kind: 'emoji', text: '🧑🏽‍💻' });
  assert.deepEqual(resolveRecordIcon({ icon: '🇨🇦' }), { kind: 'emoji', text: '🇨🇦' });
  assert.deepEqual(resolveRecordIcon({ icon: 'calendar', iconUrl: '/saved-agent.png' }), { kind: 'image', url: '/saved-agent.png' });
  assert.equal(outlineIcon({ icon: 'calendar', iconUrl: '/saved-agent.png' }, 'page.agents', '/saved-agent.png').name, 'calendar');
  for (const icon of ['unknown-future-icon', '<svg onload=alert(1)>', 'javascript:alert(1)', 'https://']) {
    assert.equal(outlineIcon({ icon }).name, 'robot');
  }
  assert.equal(outlineIcon({}, 'page.knowledge-bases').name, 'book');
});
