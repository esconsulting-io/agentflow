import { expect, test, vi } from 'vitest';
import { createLiveChat, type ChatSendOptions, type ChatSessionContext, type ChatSummary } from '../src/lib/live-chat.js';
import { SESSION_CONTEXT_MAX_BYTES, sessionContextBody } from '../src/lib/chat-wire/turn-input.js';

const saved: ChatSummary = { id: 'saved', title: 'Saved', agentId: 'agent', agentName: 'Assistant', canSend: true, active: false };

test('each turn carries the host session context current when it is sent', async () => {
  const sent: ChatSendOptions[] = [];
  let context: ChatSessionContext | undefined = { page: { page_id: 'catalog', page_label: 'Signals & policies' } };
  const chat = createLiveChat({
    key: 'session-context', list: vi.fn(), retire() {},
    load: async () => ({ conversation: saved, entries: [] }),
    async send(_id, text, options) {
      sent.push(options);
      return { conversation: saved, entries: [{ id: text, kind: 'assistant', status: 'completed', text }] };
    },
  }, () => {}, undefined, undefined, undefined, { sessionContext: () => context });
  try {
    chat.state.agent = { id: 'agent', name: 'Assistant' };
    chat.newConversation();
    await chat.send('First');
    context = { page: { page_id: 'shift', page_label: 'Shift handover', data: { well: 'A-1' } } };
    await chat.send('Second');
    context = undefined;
    await chat.send('Third');
    expect(sent.map(options => options.sessionContext)).toEqual([
      { page: { page_id: 'catalog', page_label: 'Signals & policies' } },
      { page: { page_id: 'shift', page_label: 'Shift handover', data: { well: 'A-1' } } },
      undefined,
    ]);
  } finally {
    chat.dispose();
  }
});

test('session context is copied as plain JSON and refused when AgentFlow would reject it', () => {
  const source = { page: { page_id: 'fleet', data: { rows: [1, 2] } } };
  const body = sessionContextBody(source);
  expect(body).toEqual(source);
  expect(body).not.toBe(source);

  expect(() => sessionContextBody(['page'])).toThrow('session_context must be an object');
  expect(() => sessionContextBody({ page: { size: 1n } })).toThrow('session_context must be JSON-serializable');
  const cyclic: Record<string, unknown> = {};
  cyclic.self = cyclic;
  expect(() => sessionContextBody(cyclic)).toThrow('session_context must be JSON-serializable');
  expect(() => sessionContextBody({ text: 'é'.repeat(SESSION_CONTEXT_MAX_BYTES / 2) }))
    .toThrow(`session_context cannot exceed ${SESSION_CONTEXT_MAX_BYTES} bytes`);
  expect(sessionContextBody({ text: 'a'.repeat(SESSION_CONTEXT_MAX_BYTES - 11) })).toBeTruthy();
});

test('a surface default agent starts new conversations when the person can chat with it', async () => {
  const main = { id: 'main', name: 'MainAgent' };
  const copilot = { id: 'copilot', name: 'Operations copilot' };
  let preferred: string | undefined = 'copilot';
  const chat = createLiveChat({
    key: 'default-agent', retire() {}, send: vi.fn(), load: vi.fn(),
    list: async () => ({ conversations: [], nextCursor: null, agents: [main, copilot], agent: main }),
  }, () => {}, undefined, undefined, undefined, { defaultAgentId: () => preferred });
  try {
    await chat.load();
    expect(chat.state.agent).toBe(copilot);
    chat.newConversation();
    expect(chat.active?.agentId).toBe('copilot');
    preferred = 'not-allowed';
    await chat.load();
    expect(chat.state.agent).toBe(main);
  } finally {
    chat.dispose();
  }
});
