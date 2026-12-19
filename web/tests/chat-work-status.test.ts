import test from 'node:test';
import assert from 'node:assert/strict';
import { createChatStatusPicker } from '../src/lib/chat-work-status.ts';

test('main-agent copy stays stable within a phase and uses each phrase before repeating', () => {
  const pools = {
    'direct-start': 14,
    'direct-settled': 14,
    'direct-closer': 14,
    'direct-long': 16,
    'processing-results': 7,
    'empty-retry': 3,
  } as const;
  for (const phase of Object.keys(pools) as (keyof typeof pools)[]) {
    const messages = Array.from({ length: pools[phase] }, () => {
      const pick = createChatStatusPicker();
      const message = pick(phase);
      assert.equal(pick(phase), message);
      return message;
    });
    assert.equal(new Set(messages).size, pools[phase], phase);
    assert(messages.every(message => message.length && !/(?:\.{3}|…)$/.test(message)));

    const pick = createChatStatusPicker();
    const firstAfterRefill = pick(phase);
    assert.notEqual(firstAfterRefill, messages.at(-1));
    assert.equal(pick(null), '');
    assert.notEqual(pick(phase), firstAfterRefill);
  }
});
