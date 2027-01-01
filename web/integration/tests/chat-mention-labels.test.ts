import { expect, test, vi } from 'vitest';
import { createChatMentionLabels } from '../src/lib/chat-mention-labels.js';
import type { ConversationReference } from '../src/lib/live-chat.js';

test('coalesces repeated chips and ignores a batch completed after the chat surface retires', async () => {
  const controller = new AbortController();
  const resolved = Promise.withResolvers<ReadonlyMap<string, string>>();
  const resolve = vi.fn().mockReturnValue(resolved.promise);
  const request = createChatMentionLabels(controller.signal, resolve);
  const first: ConversationReference = { kind: 'mention', type: 'contact', id: 'first', label: 'Stored name', attributes: { id: 'first' } };
  const second = { ...first, id: 'second', attributes: { id: 'second' } };
  const publish = vi.fn();
  request(first, publish);
  request(first, publish);
  request(second, publish);
  await Promise.resolve();
  expect(resolve).toHaveBeenCalledExactlyOnceWith([first, second], controller.signal);

  controller.abort();
  resolved.resolve(new Map([['first', 'Current name']]));
  await resolved.promise;
  await Promise.resolve();
  expect(publish).not.toHaveBeenCalled();
});
