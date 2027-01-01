import { expect, test, vi } from 'vitest';
import { projectChatArtifact } from '../src/lib/live-chat-workspace-view.js';

test('email thread retains the open reader on repeated projections and drops mailbox capabilities on read-only transition', () => {
  const ref = { id: 'thread', type: 'email_thread', title: 'Renewal', state: 'ready' as const };
  const value = { ...ref, generating: false, content: { messages: [] }, replyToEmail: vi.fn(), archiveEmailThread: vi.fn() };
  const selection = { ref, status: 'ready' as const, value };
  const writable = projectChatArtifact(selection, true);
  expect(writable).toMatchObject({ body: { kind: 'email_thread', options: { subject: 'Renewal',
    onReply: value.replyToEmail, onArchive: value.archiveEmailThread } } });
  if (writable?.status !== 'ready') throw Error('Expected a ready email');
  const next = projectChatArtifact(selection, true);
  expect(next?.status === 'ready' && next.body).toBe(writable.body);
  expect(projectChatArtifact(selection, false)).toMatchObject({ body: { kind: 'email_thread',
    options: { onReply: undefined, onArchive: undefined } } });
});
