import { expect, test } from 'vitest';
import { submittedChatPrompt } from '../src/lib/chat-composer-mentions.js';
import type { ChatMentionTarget } from '../src/lib/live-chat.js';

test('keeps a picked mention separate from identical typed prose when sending the prompt', () => {
  const targets = new Map<string, ChatMentionTarget>([
    ['choice', { kind: 'context', mentionType: 'account', reference: {
      ref_id: '001', ref_type: 'company', ref_system: 'crm', label: 'Harbor & Co',
    } }],
  ]);
  expect(submittedChatPrompt([
    { type: 'text', text: 'Harbor & Co asked about ' },
    { type: 'mention', label: 'Harbor & Co', value: 'choice' },
    { type: 'text', text: '.' },
  ], targets)).toBe('Harbor & Co asked about <mention type="account" id="001" name="Harbor &amp; Co" system="crm" />.');
});
