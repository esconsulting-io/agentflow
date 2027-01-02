import { projectNativeArtifact } from '../src/lib/chat-native-artifact.js';
import { expect, test, vi } from 'vitest';
import { ChatSessionChangedError, ChatTurnInFlightError, createLiveChat, type ChatRepository, type ChatSnapshot, type ChatSummary } from '../src/lib/live-chat.js';
import { assistantResponseBlocks, liveChatPresentation, projectChatTurnContent } from '../src/lib/chat-artifact-presentation.js';
import { projectChatArtifact, projectConversation, projectRecordedConversation, projectTimeline } from '../src/lib/live-chat-workspace-view.js';

test('separates assistant narration around tools while preserving literal code',()=>{
  const text="Ready.Now I'll create it:Let me check.";
  const code='\x60\x60\x60text\n'+text+'\n\x60\x60\x60';
  expect(assistantResponseBlocks(text,false)[0]?.content.data).toMatchObject({content:"Ready. Now I'll create it: Let me check."});
  expect(assistantResponseBlocks(code,false)[0]?.content.data).toMatchObject({content:code});
});

const savedConversation: ChatSummary = {
  id: 'saved', title: 'Saved conversation', agentId: 'agent', agentName: 'Assistant', canSend: true, active: false,
};

test('timeline formats structured call results while retaining Markdown and ordinary assistant replies', () => {
  const text = '{"status":"pending","message":"The answer will arrive in this conversation."}';
  const rows = projectRecordedConversation({ ...savedConversation, entries: [
    { id: 'ask', kind: 'tool', status: 'completed', text },
    { id: 'child', kind: 'agent', status: 'completed', text: '[1,2]' },
    { id: 'ordered', kind: 'agent', status: 'completed', text: '', timeline: [{ kind: 'text', text: '{"id":9007199254740993}' }] },
    { id: 'link', kind: 'tool', status: 'completed', text: '[Report](https://example.com)' },
    { id: 'reply', kind: 'assistant', status: 'completed', text },
  ] }, {});
  const json = (content: string) => ({ type: 'code', data: { language: 'json', content } });
  expect(rows.map(row => {
    const item = row.kind === 'agent-call' && row.children?.length ? row.children[0]! : row;
    return 'blocks' in item.value && item.value.blocks[0]?.content;
  })).toEqual([
    json(JSON.stringify(JSON.parse(text), null, 2)),
    json('[\n  1,\n  2\n]'),
    json('{"id":9007199254740993}'),
    { type: 'markdown', data: { content: '[Report](https://example.com)' } },
    { type: 'markdown', data: { content: text } },
  ]);
});

test('shows a host load message without Retry, then restores default recovery on a later load', async () => {
  const serviceDisabled = new Error('AgentFlow is not enabled on this host');
  const load = vi.fn<ChatRepository['load']>()
    .mockRejectedValueOnce(serviceDisabled)
    .mockRejectedValueOnce(new Error('Internal transport details'))
    .mockResolvedValueOnce({
      conversation: savedConversation,
      entries: [{ id: 'reply', kind: 'assistant', status: 'completed', text: 'Saved reply' }],
    });
  const chat = createLiveChat({
    key: 'load', list: vi.fn(), load, send: vi.fn(), retire() {},
    describeLoadError: error => error === serviceDisabled
      ? { message: 'Orion Assistant is unavailable in this demo.', retryable: false }
      : undefined,
  }, () => {});
  try {
    await chat.openConversation(savedConversation.id);
    const notice = () => projectConversation(chat.active!).notice;
    expect(notice()?.message).toBe('Orion Assistant is unavailable in this demo.');
    expect(notice()?.recovery).toBeUndefined();
    await chat.recover();
    expect(load).toHaveBeenCalledTimes(1);

    chat.returnToList();
    await chat.openConversation(savedConversation.id);
    expect(notice()).toMatchObject({
      message: 'Couldn’t load this conversation.',
      recovery: { label: 'Retry loading conversation', disabled: false },
    });
    await chat.recover();
    expect(load.mock.calls.map(([id]) => id)).toEqual(Array(3).fill(savedConversation.id));
    expect(notice()).toBeUndefined();
    expect(chat.active?.entries[0]?.text).toBe('Saved reply');
  } finally {
    chat.dispose();
  }
});

test.each([
  { name: 'a legacy repository', describeLoadError: undefined, message: 'Couldn’t load this conversation.' },
  {
    name: 'a known recoverable failure',
    describeLoadError: () => ({ message: 'The assistant is temporarily unavailable.', retryable: true }),
    message: 'The assistant is temporarily unavailable.',
  },
])('offers Retry for $name', async ({ describeLoadError, message }) => {
  const load = vi.fn<ChatRepository['load']>()
    .mockRejectedValueOnce(new Error('Internal transport details'))
    .mockResolvedValueOnce({ conversation: savedConversation, entries: [] });
  const repository: ChatRepository = { key: 'load', list: vi.fn(), load, send: vi.fn(), retire() {} };
  if (describeLoadError) repository.describeLoadError = describeLoadError;
  const chat = createLiveChat(repository, () => {});
  try {
    await chat.openConversation(savedConversation.id);
    expect(projectConversation(chat.active!).notice).toEqual({
      message, recovery: { label: 'Retry loading conversation', disabled: false },
    });
    await chat.recover();
    expect(load.mock.calls.map(([id]) => id)).toEqual([savedConversation.id, savedConversation.id]);
    expect(projectConversation(chat.active!).notice).toBeUndefined();
  } finally {
    chat.dispose();
  }
});

test('ignores a load failure after the conversation changes', async () => {
  const next = { ...savedConversation, id: 'next' };
  let supersededSignal: AbortSignal | undefined;
  const load = vi.fn<ChatRepository['load']>()
    .mockImplementationOnce((_id, signal) => {
      supersededSignal = signal;
      return new Promise((_resolve, reject) => signal.addEventListener('abort', () => reject(new Error('Aborted load')), { once: true }));
    })
    .mockResolvedValueOnce({ conversation: next, entries: [] });
  const describeLoadError = vi.fn(() => ({ message: 'Conversation unavailable.', retryable: false }));
  const chat = createLiveChat({ key: 'load', list: vi.fn(), load, describeLoadError, send: vi.fn(), retire() {} }, () => {});
  try {
    const opening = chat.openConversation(savedConversation.id);
    await chat.openConversation(next.id);
    await opening;
    expect(supersededSignal?.aborted).toBe(true);
    expect(describeLoadError).not.toHaveBeenCalled();
    expect(chat.active?.id).toBe(next.id);
    expect(projectConversation(chat.active!).notice).toBeUndefined();
  } finally {
    chat.dispose();
  }
});

test.each([
  { classified: true, message: 'Orion Assistant is unavailable in this demo.' },
  { classified: false, message: 'Couldn’t follow the saved response.' },
])('retains history and applies recovery when saved-response polling fails (classified=$classified)', async ({ classified, message }) => {
  const serviceDisabled = new Error('AgentFlow is not enabled on this host');
  const snapshot: ChatSnapshot = {
    conversation: { ...savedConversation, active: true },
    entries: [{ id: 'previous', kind: 'assistant', status: 'completed', text: 'Earlier reply' }],
  };
  const load = vi.fn<ChatRepository['load']>().mockResolvedValue(snapshot);
  const repository: ChatRepository = {
    key: 'polling', list: vi.fn(), load, send: vi.fn(), retire() {},
    async *followSaved() {
      yield snapshot;
      throw serviceDisabled;
    },
  };
  if (classified) repository.describeLoadError = error => error === serviceDisabled ? { message, retryable: false } : undefined;
  const chat = createLiveChat(repository, () => {});
  try {
    await chat.openConversation(savedConversation.id);
    await vi.waitFor(() => {
      expect(projectConversation(chat.active!).notice?.message).toBe(message);
    });
    expect(projectConversation(chat.active!).notice?.recovery).toEqual(
      classified ? undefined : { label: 'Check saved response', disabled: false },
    );
    expect(chat.active?.entries[0]?.text).toBe('Earlier reply');
    await chat.recover();
    expect(load).toHaveBeenCalledTimes(classified ? 1 : 2);
  } finally {
    chat.dispose();
  }
});

test('a saved conversation with an expired session writes Acorn sign-in copy', async () => {
  const error = Object.assign(new ChatSessionChangedError(), { message: 'Internal session diagnostics' });
  const describeLoadError = vi.fn();
  const chat = createLiveChat({
    key: 'session', list: vi.fn(), load: vi.fn().mockRejectedValue(error), describeLoadError, send: vi.fn(), retire() {},
  }, () => {});
  try {
    await chat.openConversation(savedConversation.id);
    expect(chat.active).toBeNull();
    expect(chat.state).toMatchObject({ status: 'error', error: 'The Chat session changed. Sign in again.' });
    expect(describeLoadError).not.toHaveBeenCalled();
  } finally {
    chat.dispose();
  }
});

test('a synchronous load error during inbox prefetch reaches the same conversation notice', async () => {
  const next = { ...savedConversation, id: 'next' };
  const serviceDisabled = new Error('Service disabled');
  const load = vi.fn<ChatRepository['load']>().mockImplementation(id => {
    if (id === next.id) throw serviceDisabled;
    return Promise.resolve({ conversation: savedConversation, entries: [] });
  });
  const chat = createLiveChat({
    key: 'prefetch',
    list: vi.fn().mockResolvedValue({ agent: null, conversations: [savedConversation, next], nextCursor: null }),
    load, send: vi.fn(), retire() {},
    describeLoadError: error => error === serviceDisabled
      ? { message: 'This assistant is unavailable.', retryable: false }
      : undefined,
  }, () => {});
  try {
    await chat.load();
    expect(() => chat.prefetch(next.id)).not.toThrow();
    expect(chat.active?.id).toBe(savedConversation.id);
    await chat.open(next.id);
    expect(projectConversation(chat.active!).notice?.message).toBe('This assistant is unavailable.');
    expect(projectConversation(chat.active!).notice?.recovery).toBeUndefined();
  } finally {
    chat.dispose();
  }
});

test('uses the generic notice when a host load error description throws while being read', async () => {
  const load = vi.fn<ChatRepository['load']>().mockRejectedValue(new Error('Unknown transport error'));
  const chat = createLiveChat({
    key: 'description', list: vi.fn(), load, send: vi.fn(), retire() {},
    describeLoadError: () => ({
      get message(): string { throw new Error('Internal host error'); },
      retryable: false,
    }),
  }, () => {});
  try {
    await chat.openConversation(savedConversation.id);
    expect(projectConversation(chat.active!).notice).toMatchObject({
      message: 'Couldn’t load this conversation.',
      recovery: { label: 'Retry loading conversation', disabled: false },
    });
  } finally {
    chat.dispose();
  }
});

test('keeps a queued prompt when its conversation load cannot be retried', async () => {
  vi.useFakeTimers();
  const serviceDisabled = new Error('Service disabled');
  const load = vi.fn<ChatRepository['load']>()
    .mockResolvedValueOnce({ conversation: savedConversation, entries: [] })
    .mockRejectedValue(serviceDisabled);
  const send = vi.fn<ChatRepository['send']>()
    .mockRejectedValueOnce(new ChatTurnInFlightError())
    .mockRejectedValue(serviceDisabled);
  const chat = createLiveChat({
    key: 'queue', list: vi.fn(), load, send, retire() {},
    describeLoadError: error => error === serviceDisabled
      ? { message: 'This assistant is unavailable.', retryable: false }
      : undefined,
  }, () => {}, () => 'queued-prompt');
  try {
    await chat.openConversation(savedConversation.id);
    await chat.submit('Remind me what we discussed.', {}, vi.fn(), vi.fn());
    await chat.recover();
    await chat.replayQueued('queued-prompt');
    await vi.advanceTimersByTimeAsync(1000);

    const projected = projectConversation(chat.active!);
    expect(projected.notice?.message).toBe('This assistant is unavailable.');
    expect(projected.notice?.recovery).toBeUndefined();
    expect(projected.entries).toEqual([expect.objectContaining({
      kind: 'user-message-item',
      value: expect.objectContaining({
        id: 'queued-prompt',
        actions: expect.arrayContaining([expect.objectContaining({ id: 'replay', disabled: true })]),
      }),
    })]);
    expect(send).toHaveBeenCalledTimes(1);
    expect(load).toHaveBeenCalledTimes(2);
  } finally {
    chat.dispose();
    vi.useRealTimers();
  }
});


test('a failed history load keeps the latest selection and can retry after an older request settles', async () => {
  const agent = { id: 'agent', name: 'Assistant' };
  const summary = (id: string): ChatSummary => ({
    id, title: id, agentId: agent.id, agentName: agent.name, canSend: true, active: false,
  });
  const first = summary('First');
  const older = summary('Older');
  const latest = summary('Latest');
  const oldRead = Promise.withResolvers<ChatSnapshot>();
  const latestRead = Promise.withResolvers<ChatSnapshot>();
  const load = vi.fn<ChatRepository['load']>()
    .mockResolvedValueOnce({ conversation: first, entries: [] })
    .mockReturnValueOnce(oldRead.promise)
    .mockReturnValueOnce(latestRead.promise)
    .mockResolvedValueOnce({
      conversation: latest,
      entries: [{ id: 'latest-message', kind: 'user', text: 'Recovered history', status: 'completed' }],
    });
  const chat = createLiveChat({
    key: 'history',
    async list() { return { agent, conversations: [first, older, latest], nextCursor: null }; },
    load, send: vi.fn(), retire() {},
  }, () => {});
  try {
    await chat.load();
    const openingOlder = chat.open(older.id);
    expect(chat.active).toMatchObject({ id: older.id, loading: true });
    const openingLatest = chat.open(latest.id);
    expect(chat.active).toMatchObject({ id: latest.id, loading: true });

    oldRead.resolve({
      conversation: older,
      entries: [{ id: 'old-message', kind: 'user', text: 'Superseded history', status: 'completed' }],
    });
    await openingOlder;
    expect(chat.active).toMatchObject({ id: latest.id, loading: true, entries: [] });

    latestRead.reject(new Error('History unavailable'));
    await openingLatest;
    expect(chat.active).toMatchObject({ id: latest.id, loading: false, error: 'Couldn’t load this conversation.' });
    await chat.recover();
    expect(chat.active).toMatchObject({
      id: latest.id, loading: false, error: '', entries: [{ text: 'Recovered history' }],
    });
  } finally {
    chat.dispose();
  }
});

test('retrying an older page preserves visible history and keeps the phone history rail open', async () => {
  const agent = { id: 'portfolio', name: 'Portfolio assistant' };
  const summary = (id: string, title: string): ChatSummary => ({
    id, title, agentId: agent.id, agentName: agent.name, canSend: true, active: false,
  });
  const recent = summary('recent', 'Portfolio review');
  const older = summary('older', 'Lease review');
  const list = vi.fn<ChatRepository['list']>()
    .mockResolvedValueOnce({ agent, conversations: [recent], nextCursor: 'older-page' })
    .mockRejectedValueOnce(new Error('History request failed'))
    .mockResolvedValueOnce({ agent, conversations: [older], nextCursor: null });
  const load = vi.fn<ChatRepository['load']>().mockResolvedValue({ conversation: recent, entries: [] });
  const chat = createLiveChat({ key: 'history', list, load, send: vi.fn(), retire() {} }, () => {});
  try {
    await chat.load();
    expect(chat.active?.id).toBe(recent.id);
    chat.returnToList();
    await chat.load(true);
    expect(chat.state).toMatchObject({ status: 'ready', loadMoreFailed: true, conversations: [recent] });

    await chat.load(true);
    expect(list.mock.calls.map(([, cursor]) => cursor)).toEqual([null, 'older-page', 'older-page']);
    expect(chat.state).toMatchObject({ loadMoreFailed: false, conversations: [recent, older], nextCursor: null });
    expect(chat.active).toBeNull();
    expect(load).toHaveBeenCalledTimes(1);
  } finally {
    chat.dispose();
  }
});

test('stops automatic history at repeated cursors and deduplicates all received rows', async () => {
  const agent = { id: 'agent', name: 'Assistant' };
  const recent = { id: 'recent', title: 'Recent', agentId: agent.id, agentName: agent.name, canSend: true, active: false };
  const older = { ...recent, id: 'older', title: 'Older' };
  const list = vi.fn<ChatRepository['list']>()
    .mockResolvedValueOnce({ agent, conversations: [recent, recent], nextCursor: 'page-2' })
    .mockResolvedValueOnce({ agent, conversations: [older, older], nextCursor: 'page-3' })
    .mockResolvedValueOnce({ agent, conversations: [recent], nextCursor: 'page-2' });
  const chat = createLiveChat({
    key: 'history', list, load: vi.fn().mockResolvedValue({ conversation: recent, entries: [] }), send: vi.fn(), retire() {},
  }, () => {});
  try {
    await chat.load();
    await chat.load(true);
    await chat.load(true);
    await chat.load(true);
    expect(list.mock.calls.map(([, cursor]) => cursor)).toEqual([null, 'page-2', 'page-3']);
    expect(chat.state).toMatchObject({ conversations: [recent, older], nextCursor: null });
  } finally {
    chat.dispose();
  }
});

test('a reference denial leaves the conversation open and a changed session clears it', async () => {
  const agent = { id: 'agent', name: 'Assistant' };
  const conversation = { id: 'saved', title: 'Saved', agentId: agent.id, agentName: agent.name, canSend: true, active: false };
  const readReference = vi.fn().mockRejectedValueOnce(new Error('Source unavailable')).mockRejectedValueOnce(new ChatSessionChangedError());
  const chat = createLiveChat({
    key: 'history', list: vi.fn().mockResolvedValue({ agent, conversations: [conversation], nextCursor: null }),
    load: vi.fn().mockResolvedValue({ conversation, entries: [] }), send: vi.fn(), readReference, retire() {},
  }, () => {});
  try {
    await chat.load();
    const ref = { id: 'source', type: 'kb', kind: 'citation' as const, label: 'Source', attributes: { id: 'kb' } };
    await expect(chat.readReference(ref, new AbortController().signal)).rejects.toThrow('Source unavailable');
    expect(chat.active?.id).toBe(conversation.id);
    await expect(chat.readReference(ref, new AbortController().signal)).rejects.toBeInstanceOf(ChatSessionChangedError);
    expect(chat.active).toBeNull();
    expect(chat.state).toMatchObject({ status: 'error', conversations: [] });
  } finally {
    chat.dispose();
  }
});

test('combo charts retain series, missing values and export columns in the native dataset viewer', () => {
  const ref = { id: 'orders', type: 'chart', title: 'Orders', state: 'ready' } as const;
  const source = { ...ref, generating: false, content: {
    kind: 'combo', categories: ['Jan', 'Feb'], unit: 'orders',
    series: [{ type: 'bar', name: 'Category', data: [0, 25] }, { type: 'line', name: 'Target', data: [20, null] }],
  } };
  const body = projectNativeArtifact({ ref, value: source, status: 'ready' }, source, false, vi.fn());
  if (body?.kind !== 'dataset' || body.value.state !== 'ready') throw Error('Missing native chart');
  const { dataset, presentation } = body.value;
  expect(dataset.columns.map(column => column.name)).toEqual(['Category 2', 'Category', 'Target']);
  expect(dataset.rows).toEqual([
    { 'Category 2': 'Jan', Category: 0, Target: 20 },
    { 'Category 2': 'Feb', Category: 25, Target: null },
  ]);
  expect(presentation).toMatchObject({
    kind: 'chart', config: { axisTitles: { y: 'orders' } },
    value: { categoryLabel: 'Category 2', series: [{ kind: 'bar', label: 'Category' }, { kind: 'line', label: 'Target' }] },
  });
});

test('a completed inline chart reads its saved dataset on demand and renders the actual series', async () => {
  const { artifacts } = liveChatPresentation('<artifact-marker type="chart" id="weekly" stream_status="complete" has_renderable_payload="true" />');
  const chat = createLiveChat({
    key: 'visual', list: vi.fn(), retire() {},
    artifactTypes: async () => new Map([['chart', { display_mode: 'inline', auto_open: 'never' }]]),
    async send(id, _text, _options, publish) {
      publish({ id: 'edit', kind: 'assistant', status: 'pending', text: '', artifacts: [{
        ...artifacts[0]!, state: 'partial', title: 'Active users',
        update: { conversationId: id, seq: 1, content: { title: 'Active users' }, artifactState: { stream_status: 'complete' } },
      }] });
      return { conversation: savedConversation, entries: [
        { id: 'reply', kind: 'assistant', status: 'completed', text: 'Weekly trend', artifacts },
        { id: 'edit', kind: 'assistant', status: 'completed', text: 'Renamed.' },
      ] };
    },
    load: async () => ({ conversation: savedConversation, entries: [
      { id: 'reply', kind: 'assistant', status: 'completed', text: 'Weekly trend', artifacts },
    ] }),
  }, () => {});
  const dataset = { total_rows: 1, truncated: false, columns: [{ name: 'week' }, { name: 'users' }], rows: [{ week: 'W1', users: 1380 }] };
  const read = vi.fn(async () => ({
    id: 'weekly', type: 'chart', title: 'Users', generating: false,
    content: { kind: 'line', dataset, label_key: 'week', series: [{ key: 'users', label: 'Users' }] },
  }));
  try {
    await chat.openConversation(savedConversation.id);
    const currentPreview = () => projectTimeline(chat.active!, undefined, { active: true, canWrite: true, read })
      .flatMap(row => row.kind === 'main-agent-turn' ? row.timeline ?? [] : [row])
      .find(row => row.kind === 'inline-media');
    const preview = currentPreview();
    expect(read).not.toHaveBeenCalled();
    if (preview?.kind !== 'inline-media') throw Error('Missing inline chart');
    const render = await preview.value.load(new AbortController().signal);
    if (typeof render !== 'function') throw Error('Missing chart renderer');
    expect(render(true)).toMatchObject({
      kind: 'dataset', value: { title: 'Users', chartLayout: undefined, state: 'ready', dataset, presentation: { kind: 'chart', plot: 'line' } },
    });
    await chat.send('Rename it');
    const updated = currentPreview();
    if (updated?.kind !== 'inline-media') throw Error('Missing edited chart');
    expect(updated.value.id).toBe(preview.value.id);
    expect(updated.value.revision).not.toBe(preview.value.revision);
  } finally { chat.dispose(); }
});

test('a new chat keeps its initial thinking message across the save acknowledgement', async () => {
  const status = () => projectTimeline(chat.active!).find(row => row.kind === 'main-agent-turn')?.value.live;
  const messages: unknown[] = [];
  const chat = createLiveChat({
    key: 'first-turn', list: vi.fn(), load: vi.fn(), retire() {},
    async send(_id, _text, _options, _publish, control) {
      messages.push(status());
      control(async () => {}, savedConversation);
      messages.push(status());
      return { conversation: savedConversation, entries: [{ id: 'reply', kind: 'assistant', status: 'completed', text: 'Hello' }] };
    },
  }, () => {});
  try {
    chat.state.agent = { id: 'agent', name: 'Assistant' };
    chat.newConversation();
    await chat.send('Hello');
    expect(messages[0]).toMatchObject({ phase: 'starting', message: expect.stringMatching(/\S/) });
    expect(messages[1]).toEqual(messages[0]);
    expect(status()).toBeUndefined();
  } finally {
    chat.dispose();
  }
});

test('history stays closed, custom content renders inline and only a new eligible panel opens once', async () => {
  const ref = (id: string, type: string) => ({ id, type, state: 'ready' as const, title: id });
  const saved = ref('saved', 'chart');
  const custom = ref('form', 'tenant_survey');
  const manual = ref('manual', 'notes');
  const fresh = ref('fresh', 'chart');
  const history = { id: 'old', kind: 'assistant' as const, status: 'completed' as const, text: '', artifacts: [saved, custom] };
  const reply = { ...history, id: 'new', artifacts: [manual, fresh] };
  const read = vi.fn(async (_conversation: string, id: string) => ({
    id, type: id === 'form' ? 'tenant_survey' : 'chart', title: id, generating: false, content: { title: id },
  }));
  const chat = createLiveChat({
    key: 'catalog', list: vi.fn(), retire() {}, artifact: read,
    artifactTypes: async () => new Map([
      ['chart', { display_mode: 'panel', auto_open: 'on_complete' }],
      ['tenant_survey', { display_mode: 'inline', auto_open: 'on_complete' }],
      ['notes', { display_mode: 'panel', auto_open: 'never' }],
    ]),
    load: async () => ({ conversation: savedConversation, entries: [history] }),
    async send(_id, _text, _options, publish) {
      publish({ ...reply, artifacts: [manual, { ...fresh, state: 'partial' }] });
      await new Promise(resolve => setTimeout(resolve, 0));
      expect(chat.active?.artifact).toBeNull();
      publish(reply);
      await vi.waitFor(() => expect(chat.active?.artifact?.ref.id).toBe('fresh'));
      chat.closeArtifact();
      publish(reply);
      return { conversation: savedConversation, entries: [history, reply] };
    },
  }, () => {});
  try {
    await chat.openConversation(savedConversation.id);
    expect(chat.active?.artifact).toBeNull();
    const rows = projectTimeline(chat.active!, undefined, { active: true, canWrite: true, read: id => read('saved', id) })
      .flatMap(row => row.kind === 'main-agent-turn' ? row.timeline ?? [] : [row]);
    expect(rows.filter(row => row.kind === 'artifact-result-item').map(row => row.value.artifactId)).toEqual(['saved']);
    const inline = rows.find(row => row.kind === 'inline-media');
    if (!inline) throw Error('Missing inline form');
    const render = await inline.value.load(new AbortController().signal);
    if (typeof render !== 'function') throw Error('Missing renderer');
    expect(render(true)).toMatchObject({ kind: 'generic', value: { id: 'form' } });
    expect(await chat.send('show charts')).toBe(true);
    expect(chat.active?.artifact).toBeNull();
    expect(read.mock.calls.map(([, id]) => id)).toEqual(['form', 'fresh']);
  } finally { chat.dispose(); }
});

test.each(['carousel', 'gallery', 'split'])('%s stays grouped across split stream tokens and saved history', async mode => {
  const first = '<artifact-marker type="chart" id="one" stream_status="complete" />';
  const next = '<artifact-marker type="table" id="two" stream_status="complete" />';
  const example = 'Example: `<' + mode + '>`';
  const chunks = [example + '\n<' + mode.slice(0, 2), mode.slice(2) + '>\n' + first, '\n' + next, '</' + mode, '>\nAfter'];
  const source = chunks.join('');
  const chat = createLiveChat({
    key: 'layouts', list: vi.fn(), retire() {}, send: vi.fn(),
    load: async () => ({ conversation: savedConversation, entries: [] }),
  }, () => {});
  try {
    await chat.openConversation(savedConversation.id);
    for (let count = 1; count <= chunks.length; count++) {
      const streaming = count < chunks.length;
      const text = streaming ? chunks.slice(0, count).join('') : source;
      const response = liveChatPresentation(text, streaming);
      const parts = streaming ? chunks.slice(0, count).map(text => ({ kind: 'text' as const, text })) : [];
      const projected = projectChatTurnContent(parts, response, streaming);
      expect(response.text.split('\n').filter(Boolean)).toEqual(streaming ? [example] : [example, 'After']);
      const entries = projectTimeline({ ...chat.active!, entries: [{
        id: 'answer', kind: 'assistant', status: streaming ? 'pending' : 'completed', text: response.text, ...projected,
      }] });
      const turn = entries.find(row => row.kind === 'main-agent-turn');
      const groups = turn?.timeline?.filter(row => row.kind === 'content-group') ?? [];
      expect(groups).toHaveLength(count === 1 ? 0 : 1);
      if (count > 1) {
        expect(groups[0]?.value.presentation).toBe(mode);
        expect(groups[0]?.children?.map(row => row.kind === 'artifact-result-item' && row.value.artifactId))
          .toEqual(count === 2 ? ['one'] : ['one', 'two']);
      }
    }
  } finally { chat.dispose(); }
});

test.each([
  ['draft_email', 'complete'], ['report', 'complete'], ['report', 'cancelled'], ['report', 'error'],
])('keeps the open %s during an update ending in %s', async (type, phase) => {
  const ref = { id: 'draft', type, title: 'Renewal', state: 'ready' as const };
  const history = { id: 'saved-answer', kind: 'assistant' as const, status: 'completed' as const, text: '', artifacts: [ref] };
  const chat = createLiveChat({
    key: 'draft', list: vi.fn(), retire() {},
    artifact: async () => ({ ...ref, generating: false, content: { subject: 'Original' } }),
    load: async () => ({ conversation: savedConversation, entries: [history] }),
    async send(_id, _text, _options, publish) {
      const update = (seq: number, subject: string) => ({ conversationId: 'saved', seq, content: { subject } });
      publish({ ...history, id: 'edit', status: 'pending', artifacts: [{ ...ref, state: 'partial', update: update(1, 'Re') }] });
      expect(chat.active?.artifact?.value).toMatchObject({ generating: false, content: { subject: 'Original' } });
      const edited = { ...history, id: 'edit', artifacts: [{ ...ref, state: 'partial' as const,
        update: { ...update(2, 'Revised'), artifactState: { stream_status: phase } } }] };
      publish(edited);
      expect(chat.active?.artifact?.value?.content).toEqual({ subject: phase === 'complete' ? 'Revised' : 'Original' });
      return { conversation: savedConversation, entries: [history, edited] };
    },
  }, () => {});
  try {
    await chat.openConversation('saved');
    await chat.openArtifact(ref);
    expect(await chat.send('Revise this')).toBe(true);
  } finally { chat.dispose(); }
});

test('an artifact action refreshes when its reply leaves a question open', async () => {
  const ref = { id: 'report', type: 'report', title: 'Orders', state: 'ready' as const };
  const history = { id: 'turn', kind: 'assistant' as const, status: 'completed' as const, text: '', artifacts: [ref] };
  const reply = { id: 'updated', kind: 'assistant' as const, status: 'completed' as const, text: 'Report revised.' };
  const question = { id: 'question', kind: 'interaction' as const, status: 'pending' as const, text: '', interaction: {
    type: 'question' as const, requestId: 'format', state: 'open' as const,
    questions: [{ id: 'format', kind: 'free-text' as const, prompt: 'Which format?' }],
  } };
  const deadline = new AbortController();
  const timeout = vi.spyOn(AbortSignal, 'timeout').mockReturnValue(deadline.signal);
  let answer!: () => void;
  const answered = new Promise<void>(resolve => { answer = resolve; });
  let content = 'Original';
  let submit!: () => void;
  const chat = createLiveChat({
    key: 'report', list: vi.fn(), retire() {},
    load: async () => ({ conversation: savedConversation, entries: [history] }),
    async artifact(_conversation, _id, _signal, onWrite) {
      submit = () => onWrite?.('call');
      return { ...ref, generating: false, content: { content } };
    },
    async *watchBackground(_id, signal) {
      yield { conversation: savedConversation, entries: [history, reply, question] };
      await answered;
      signal.throwIfAborted();
      yield { conversation: savedConversation, entries: [
        history, reply,
        { ...question, status: 'completed', interaction: { ...question.interaction, state: 'answered', answers: { format: 'CSV' } } },
      ] };
    },
  }, () => {});
  try {
    await chat.openConversation('saved');
    await chat.openArtifact(ref);
    content = 'Revised';
    submit();
    await vi.waitFor(() => expect(chat.active?.artifact?.value?.content).toEqual({ content: 'Revised' }));
    expect(chat.active?.entries.at(-1)?.interaction?.state).toBe('open');
    deadline.abort();
    answer();
    await vi.waitFor(() => expect(chat.active?.entries.at(-1)?.interaction?.state).toBe('answered'));
  } finally {
    timeout.mockRestore();
    chat.dispose();
  }
});

test('a failed refresh keeps the last report until retry succeeds or access is revoked', async () => {
  const ref = { id: 'report', type: 'report', title: 'Orders', state: 'ready' as const };
  const history = { id: 'turn', kind: 'assistant' as const, status: 'completed' as const, text: '', artifacts: [ref] };
  let status = 200;
  let refresh!: () => void;
  const chat = createLiveChat({
    key: 'report', list: vi.fn(), retire() {},
    load: async () => ({ conversation: savedConversation, entries: [history] }),
    async artifact(_conversation, _id, _signal, onWrite) {
      refresh = () => onWrite?.('save');
      if (status >= 400) throw Object.assign(new Error('internal details'), { status });
      return { ...ref, generating: false, content: { content: status === 200 ? 'Original' : 'Revised' } };
    },
  }, () => {});
  try {
    await chat.openConversation('saved');
    await chat.openArtifact(ref);
    const selection = chat.active!.artifact!;
    status = 503;
    refresh();
    await vi.waitFor(() => expect(selection.failure?.retryable).toBe(true));
    expect(selection.value?.content).toEqual({ content: 'Original' });
    status = 201;
    await chat.openArtifact(selection.ref);
    expect(selection.failure).toBeUndefined();
    expect(selection.value?.content).toEqual({ content: 'Revised' });
    status = 403;
    refresh();
    await vi.waitFor(() => expect(selection.status).toBe('error'));
    expect(selection.failure?.retryable).toBe(false);
    expect(selection.value).toBeNull();
    const rows = projectTimeline(chat.active!).flatMap(row => row.kind === "main-agent-turn" ? row.timeline ?? [] : [row]);
    expect(rows.find(row => row.kind === "artifact-result-item")?.value).toMatchObject({ state: "unavailable", statusLabel: "Unavailable" });
  } finally { chat.dispose(); }
});

test.each(['entity_brief', 'data_dictionary'])('%s shows a table skeleton until its rows arrive', type => {
  const ref = { id: 'reference', type, title: 'Renewal', state: 'ready' as const };
  expect(projectChatArtifact({ ref, status: 'loading', value: null })).toMatchObject({
    status: 'loading', loadingShape: 'table',
  });
});

test('report loading gives way to available prose while the report is still generating', () => {
  const ref = { id: 'report', type: 'report', title: 'Orders', state: 'ready' as const };
  expect(projectChatArtifact({ ref, status: 'loading', value: null })).toMatchObject({
    status: 'loading', loadingShape: 'document',
  });
  const value = { ...ref, generating: true, content: { content_preview: 'First findings' } };
  expect(projectChatArtifact({ ref, status: 'ready', value })).toMatchObject({
    status: 'ready', body: { kind: 'report', value: { state: 'generating', content: 'First findings' } },
  });
});

test('saved inline trends join surrounding prose in marker order and invalidate on revision', async () => {
  const marker = (id: string) => '<artifact-marker type="sparkline" id="' + id + '" display_mode="inline" stream_status="complete" />';
  const text = 'Orders rose to 84 ' + marker('orders') + ', delivery time ' + marker('time') + '.';
  const response = liveChatPresentation(text);
  const content = projectChatTurnContent([{kind:'text', text}], response, false);
  const artifact = async (_conversation: string, id: string) => ({
    id, type: 'sparkline', generating: false, title: id,
    content: { variant: 'inline', title: id, values: id === 'orders' ? [60,84] : [30,24] },
  });
  const chat = createLiveChat({
    key: 'trend', list: vi.fn(), retire() {}, send: vi.fn(), artifact,
    load: async () => ({ conversation: savedConversation, entries: [
      { id: 'reply', kind: 'assistant', status: 'completed', text: response.text, ...content },
    ] }),
  }, () => {});
  try {
    await chat.openConversation(savedConversation.id);
    const conversation = chat.active!;
    const read = (id:string, signal:AbortSignal) => chat.readArtifact(conversation, id, signal);
    const rows = () => projectTimeline(conversation, undefined, { active:true, canWrite:true, read })
      .flatMap(row => row.kind === 'main-agent-turn' ? row.timeline ?? [] : [row]);
    const signal = new AbortController().signal;
    await read('time', signal);
    await read('orders', signal);
    expect(rows()).toMatchObject([{ kind:'assistant-response-item', value:{ blocks:[{content:{ type:'markdown', data:{
      content:'Orders rose to 84 <sparkline id="0"/>, delivery time <sparkline id="1"/>.',
      inlineTrends:[{title:'orders',values:[60,84]},{title:'time',values:[30,24]}],
    }}}] } }]);
    conversation.artifactRevisions = new Map([['orders','edited']]);
    expect(rows().filter(row => row.kind === 'inline-media')).toHaveLength(1);
  } finally { chat.dispose(); }
});

test('a saved batch outcome loads as a table and names a single summary for recovery', () => {
  const ref = { id: 'changes', type: 'change_results', title: 'Account updates', state: 'ready' as const };
  expect(projectChatArtifact({ ref, status: 'loading', value: null })).toMatchObject({
    loadingShape: 'table', artifactLabel: 'change summary',
  });
});

test('runtime projection keeps zero and reports partial Python input and console output', () => {
  const ref = { id: 'run', type: 'python_execution_result', title: 'Python completed', state: 'ready' } as const;
  const source = { ...ref, generating: false, content: {
    status: 'success', execution_time: 0.125, result: 0, code: 'result = 0',
    dataset: { rows: 25, truncated: true }, stdout: 'Start', stdout_truncated: true, stdout_char_limit: 5,
  } };
  const body = projectNativeArtifact({ ref, value: source, status: 'ready' }, source, false, vi.fn());
  expect(body).toMatchObject({ kind: ref.type, value: {
    language: 'python', datasetTruncated: true,
    stdoutLimit: 5, stdout: 'Start', resultText: '0', resultKind: 'text',
  } });
  expect(body).not.toHaveProperty('value.runtimeMs');
  expect(body).not.toHaveProperty('value.datasetRows');
});

test('published SugarBun rows retain their shape and have no source', () => {
  const ref = { id: 'run', type: 'runtime_result', title: 'JavaScript result', state: 'ready' } as const;
  const rows = [{ region: 'West', amount: 12 }];
  const source = { ...ref, generating: false, content: {
    language: 'javascript', status: 'success', execution_time: 0.002, result: rows,
  } };
  const body = projectNativeArtifact({ ref, value: source, status: 'ready' }, source, false, vi.fn());
  if (body?.kind !== 'runtime_result') throw Error('Missing runtime result');
  expect(body.value.language).toBe('javascript');
  expect(body.value.code).toBeUndefined();
  expect(JSON.parse(body.value.resultText!)).toEqual(rows);
});
