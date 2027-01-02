import { expect, test, vi } from 'vitest';
import { composeChatState } from '../src/components/chat/chat-composition.js';
import { createArtifactProjector, type ArtifactRenderers } from '../src/lib/chat-artifact-selection.js';
import { createLiveChat, type ChatRepository } from '../src/lib/live-chat.js';

test('history belongs to the inbox and workspace only', () => {
  const repository: ChatRepository = {
    key: 'session', list: vi.fn(), load: vi.fn(), send: vi.fn(), retire() {}, listSavedConversations: vi.fn(),
  };
  const chat = createLiveChat(repository, () => {});
  const session = { id: 'one', title: 'Current', entries: [] };
  const state = (mode: { inbox?: boolean; focused?: boolean; conversationId?: string }) =>
    composeChatState(chat, { repository, ...mode }, [session], () => undefined, true, 'Meta+J');
  try {
    expect(state({})).toMatchObject({ listTitle: 'Chats', searchPresentation: 'rail', search: true });
    expect(state({ inbox: true })).toMatchObject({
      listTitle: 'Inbox', searchPresentation: 'default', listFilter: { value: 'all' }, createShortcut: 'Meta+J',
    });
    for (const mode of [{ focused: true }, { conversationId: 'one' }]) {
      const result = state(mode);
      expect(result.items).toEqual([]);
      expect(result.sessions[0]).toBe(session);
      expect(result.listTitle).toBeUndefined();
      expect(result.allowCreate).toBeUndefined();
    }
  } finally {
    chat.dispose();
  }
});

const report = { id: 'report/one', type: 'report', title: 'Report', content: 'Summary', generating: false };
const selected = { status: 'ready', ref: { ...report, state: 'ready' }, value: report } as const;

test('nested report readers are read-only and cannot follow a cycle or a mismatched response', async () => {
  const renderers: ArtifactRenderers = { project: vi.fn((_, __, ___, fallback) => fallback), dispose() {} };
  const read = vi.fn(async (id: string) => ({ ...report, id: id === 'wrong' ? 'unexpected' : id }));
  const project = createArtifactProjector('conversation', renderers, read);
  const view = project(selected, true, vi.fn());
  if (view?.status !== 'ready' || view.body.kind !== 'report' || !view.body.loadArtifact) throw Error('Missing report');
  const signal = new AbortController().signal;
  await expect(view.body.loadArtifact(report.id, signal)).rejects.toThrow('Circular');
  expect(read).not.toHaveBeenCalled();
  await expect(view.body.loadArtifact('wrong', signal)).rejects.toThrow('unavailable');
  const nested = await view.body.loadArtifact('child', signal);
  expect(renderers.project).toHaveBeenLastCalledWith('conversation', expect.anything(), false,
    expect.anything(), expect.any(Function), JSON.stringify([report.id, 'child']));
  if (nested.kind !== 'report' || !nested.loadArtifact) throw Error('Missing nested report');
  await expect(nested.loadArtifact(report.id, signal)).rejects.toThrow('Circular');
});

test('host readers take precedence over built-in readers', () => {
  const custom = { id: report.id, title: report.title, status: 'ready', body: { kind: 'prepared', mount: () => () => {} } } as const;
  const project = createArtifactProjector('conversation', { project: () => custom, dispose() {} });
  expect(project(selected, false, vi.fn())).toBe(custom);
});
