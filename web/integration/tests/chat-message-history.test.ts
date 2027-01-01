import { expect, test, vi } from 'vitest';
import { projectChatArtifact } from '../src/lib/live-chat-workspace-view.js';

test('message history retains the reader and removes sending in read-only mode while allowing thread retrieval', () => {
  const ref = { id: 'history', type: 'message_history', title: 'Updates', state: 'ready' as const };
  const value = { ...ref, generating: false, content: { messages: [] }, sendMessageReply: vi.fn(), loadMessageThread: vi.fn() };
  const selection = { ref, status: 'ready' as const, value };
  const ready = projectChatArtifact(selection, true);
  expect(ready).toMatchObject({ body: { kind: 'message_history', options: { onSend: value.sendMessageReply } } });
  const repeat = projectChatArtifact(selection, true);
  expect(repeat?.status === 'ready' && repeat.body).toBe(ready?.status === 'ready' && ready.body);
  expect(projectChatArtifact(selection, false)).toMatchObject({ body: { kind: 'message_history',
    options: { onSend: undefined, onLoadThread: value.loadMessageThread } } });
});
