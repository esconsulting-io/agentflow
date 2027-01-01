import { expect, test, vi } from 'vitest';
import { readFailure } from '../src/lib/read-recovery.js';
import { projectRecordedConversation, projectTimeline } from '../src/lib/live-chat-workspace-view.js';
import { ChatSessionChangedError, createLiveChat, previousTurnModel } from '../src/lib/live-chat.js';
import { createSdkChatRepository, projectSavedConversationTimeline } from '../src/lib/sdk-chat-repository.js';

test.each(['approved', 'denied', 'pending'])('restores a %s approval under only its own call once decided', decision => {
  const root = { call_id: 'root', root_call_id: 'root' };
  const calls = ['first', 'second'].map(call_id => ({
    type: 'end', call_id, parent_call_id: 'root', call_type: 'tool', metadata: { display_name: 'Read wiki' },
    content: { result: 'Outline' },
  }));
  const entries = projectSavedConversationTimeline([{
    id: 'reply', role: 'assistant', content: 'Done', metadata: { root_call_id: 'root' },
    unifiedEvents: [
      { ...calls[0], type: 'start', content: decision === 'denied' ? {} : { input: { repo: 'pallets/flask', token: 'private' } } },
      ...calls,
      { ...root, type: 'approval_required', content: { id: 'check', call_id: 'first', tool_name: 'read_wiki', arguments: { repo: 'original', token: 'private' } } },
      { ...root, type: 'approval_' + decision, content: { id: 'check' } },
      { ...root, type: 'delta', content: 'Done' },
    ],
  }], 'chat', false);
  const timeline = projectRecordedConversation({
    id: 'chat', title: 'Tour', active: false, agentId: 'agent', agentName: 'Guide', entries,
  }, { part: 'activity' });
  const group = timeline[0];
  if (group?.kind !== 'activity-group') throw Error('Expected tool activity');
  expect(group.value.label).toBe('Ran 2 steps');
  expect(group.children).toHaveLength(2);
  expect(group.children![1]).not.toHaveProperty('children');
  const other = group.children![1];
  if (other?.kind !== 'tool-call-reader') throw Error('Expected the second tool call');
  expect(other.value.inputDecision).toBeUndefined();
  if (decision === 'pending') {
    expect(timeline[1]?.kind).toBe('approval-card');
    expect(group.children![0]).not.toHaveProperty('children');
  } else {
    expect(timeline).toHaveLength(1);
    expect(group.children![0]).not.toHaveProperty('children');
    expect(group.children![0]).toMatchObject({ kind: 'tool-call-reader', value: {
      inputDecision: decision, input: { language: 'json', content: JSON.stringify({
        repo: decision === 'denied' ? 'original' : 'pallets/flask', token: '[REDACTED]',
      }, null, 2) },
    } });
    if (decision === 'denied') expect(group.children![0]?.value).toMatchObject({
      activity: { status: 'skipped' }, blocks: [],
    });
  }
});

test.each([true, false])('restored database failure respects retryable=%s without exposing diagnostics', async retryable => {
  const entries = projectSavedConversationTimeline([
    { id: 'question', role: 'user', content: 'Show a chart' },
    {
      id: 'seg_failed', role: 'assistant', request_user_part_id: 'question',
      content: '**Error**: Agent run failed.', timestamp: 1797614017636,
      metadata: { agent_id: 'original', is_error: true, root_call_id: 'root', error_type: 'DatabaseBusyError', error_message: 'private', retryable },
      unifiedEvents: [{ type: 'delta', call_id: 'root', content: '**Error**: Agent run failed.' }],
    },
  ], 'conv_busy', false);
  const conversation = { id: 'conv_busy', title: 'Charts', agentId: 'agent', agentName: 'Main', canSend: true, active: false };
  const chat = createLiveChat({
    key: 'busy', list: vi.fn(), load: async () => ({ conversation, entries }), send: vi.fn(), retire() {},
  }, () => {});
  try {
    await chat.openConversation(conversation.id);
    const rows = projectTimeline(chat.active!, undefined, undefined, false, { feedback: false, delete: false, canReplay: true }, {
      agentIcon: id => ({ kind: 'image', src: '/agents/' + id + '.png' }),
    });
    expect(rows.at(-1)).toMatchObject({ kind: 'agent-error-item', value: {
      agent: { id: 'original', icon: { kind: 'image', src: '/agents/original.png' } },
      message: 'Please try again in a moment.', actions: retryable ? [{ id: 'retry', label: 'Retry', disabled: false }] : [],
    } });
    expect(JSON.stringify(rows)).not.toContain('private');
  } finally { chat.dispose(); }
});

test('an unauthenticated client is accepted only with explicit loopback development mode', async () => {
  for (const [endpoint, localDevelopment] of [
    ['https://api.example.invalid', undefined], ['https://api.example.invalid', true],
    ['http://api.example.invalid', true], ['http://127.0.0.1:8001', undefined],
  ] as const) {
    const fetcher = vi.fn<typeof fetch>();
    const repository = createSdkChatRepository({
      client: { endpoint, auth: { headers: async () => ({}) }, transport: { extra_headers: {}, timeout: 10_000 } },
      session: {}, localDevelopment, fetch: fetcher,
    });
    try {
      await expect(repository.list(new AbortController().signal)).rejects.toBeInstanceOf(ChatSessionChangedError);
      expect(fetcher).not.toHaveBeenCalled();
    } finally { repository.retire(); }
  }
  const paths: string[] = [];
  const repository = createSdkChatRepository({
    client: { endpoint: 'http://127.0.0.1:8001', auth: { headers: async () => ({}) }, transport: { extra_headers: {}, timeout: 10_000 } },
    session: {}, localDevelopment: true,
    fetch: async (input, init) => {
      expect(new Headers(init?.headers).has('authorization')).toBe(false);
      const path = new URL(String(input)).pathname; paths.push(path);
      if (path === '/api/v1/settings') return Response.json({ tenant_name: 'agentflow', user_id: 'local-admin', settings: {} });
      if (path === '/api/v1/agents') return Response.json([]);
      throw Error(`Unexpected local request: ${path}`);
    },
  });
  try {
    const page = await repository.list(new AbortController().signal, null, { history: false });
    expect(page).toMatchObject({ conversations: [], nextCursor: null, agent: null });
    expect(paths).toEqual(['/api/v1/settings', '/api/v1/agents']);
  } finally { repository.retire(); }
});

test('chat writes use the current credential and the verified tenant on the Core endpoints', async () => {
  let token = 'first';
  const calls: { path: string; method: string; body?: unknown }[] = [];
  const repository = createSdkChatRepository({
    client: {
      endpoint: 'https://example.invalid', auth: { headers: async () => ({ authorization: 'Bearer ' + token }) },
      transport: { extra_headers: { 'x-agentflow-tenant': 'workspace' }, timeout: 10 },
    },
    session: {},
    fetch: async (input, init) => {
      const headers = new Headers(init?.headers);
      expect(headers.get('authorization')).toBe('Bearer ' + token);
      expect(headers.get('x-agentflow-tenant')).toBe('workspace');
      const path = new URL(String(input)).pathname;
      if (path === '/api/v1/settings') return Response.json({ tenant_name: 'workspace', user_id: 'person', settings: {} });
      calls.push({ path, method: init!.method!, body: init?.body ? JSON.parse(String(init.body)) : undefined });
      return new Response(null, { status: 204 });
    },
  });
  const signal = new AbortController().signal;
  try {
    await repository.renameConversation!('saved', 'New title', signal);
    token = 'second';
    await repository.archiveConversation!('saved', signal);
    await repository.deleteConversation!('saved', signal);
    expect(calls).toEqual([
      { path: '/api/v1/conversations/saved', method: 'PATCH', body: { title: 'New title' } },
      { path: '/api/v1/conversations/saved', method: 'PATCH', body: { is_active: false } },
      { path: '/api/v1/conversations/saved', method: 'DELETE', body: undefined },
    ]);
  } finally { repository.retire(); }
});

test('a forbidden background stream verifies conversation access and surfaces the denial', async () => {
  const paths: string[] = [];
  const repository = createSdkChatRepository({
    client: { endpoint: 'https://example.invalid', auth: { headers: async () => ({ authorization: 'Bearer test' }) }, transport: { extra_headers: {}, timeout: 10 } },
    session: {},
    fetch: async (input, init) => {
      const path = new URL(String(input)).pathname;
      paths.push(path);
      if (path === '/api/v1/settings') return Response.json({ tenant_name: 'workspace', user_id: 'person', settings: {} });
      if (path.endsWith('/changes/stream')) {
        expect(new Headers(init?.headers).get('accept')).toBe('text/event-stream');
        return Response.json({detail:'Forbidden'}, {status:403});
      }
      return Response.json({detail:'Gone'}, {status:404});
    },
  });
  try {
    await expect(repository.watchBackground!('saved', new AbortController().signal)[Symbol.asyncIterator]().next()).rejects.toMatchObject({status_code:404});
    expect(paths).toEqual(['/api/v1/settings','/api/v1/conversations/saved/changes/stream','/api/v1/conversations/saved']);
  } finally { repository.retire(); }
});

test('conversation reads preserve server retry instructions', async () => {
  for (const [detail, retryable, retryAfter] of [
    [{}, true, 60],
    [{ retryable: false, retry_after_seconds: 90 }, false, 90],
  ] as const) {
    const repository = createSdkChatRepository({
      client: { endpoint: 'http://localhost:8001', auth: { headers: async () => ({}) }, transport: { extra_headers: {}, timeout: 10 } },
      session: {}, localDevelopment: true,
      fetch: async input => {
        const path = new URL(String(input)).pathname;
        if (path === '/api/v1/settings') return Response.json({ tenant_name: 'agentflow', user_id: 'local-admin', settings: {} });
        if (path === '/api/v1/agents') return Response.json([]);
        return Response.json({ detail }, { status: 429, headers: { 'Retry-After': '60' } });
      },
    });
    try {
      await expect(repository.list(new AbortController().signal).catch(readFailure)).resolves.toEqual({ status: 429, retryable, retryAfter });
    } finally { repository.retire(); }
  }
});

test('delegation uses catalog identity without granting picker access or guessing a duplicate display name', async () => {
  const repository = createSdkChatRepository({
    client: { endpoint: 'http://127.0.0.1:8001', auth: { headers: async () => ({}) }, transport: { extra_headers: {}, timeout: 10_000 } },
    session: {}, localDevelopment: true,
    resolveAgentIcon: ({ icon }) => icon ? { kind: 'font', className: 'icon', glyph: icon } : undefined,
    fetch: async input => {
      const path = new URL(String(input)).pathname;
      if (path === '/api/v1/settings') return Response.json({ tenant_name: 'agentflow', user_id: 'local-admin', settings: {} });
      if (path === '/api/v1/agents') return Response.json([
        { id: 'main', name: 'MainAgent', display_name: 'Main', icon: 'brain', llm_config: { model: 'default', reasoning: { mode: 'effort', effort: 'low' } } },
        { id: 'a', name: 'SearchAgent', display_name: 'Research', icon: 'search', llm_config: { model: 'default' } },
        { id: 'b', name: 'DataAgent', display_name: 'Research', icon: 'database', llm_config: { model: 'default' } },
      ]);
      throw Error('Unexpected request ' + path);
    },
  });
  try {
    const page = await repository.list(new AbortController().signal, null, { history: false });
    expect(page.agents).toMatchObject([{ id: 'main', defaultModel: 'default', defaultReasoningEffort: 'low' }]);
    const resolve = (id?: string, name?: string, icon?: string) => repository.agentIcon!(id, name, icon, () => {});
    expect(resolve('b', 'SearchAgent')).toMatchObject({ glyph: 'database' });
    expect(resolve(undefined, 'SearchAgent')).toMatchObject({ glyph: 'search' });
    expect(resolve(undefined, 'Research')).toBeUndefined();
    expect(resolve('deleted', 'Main', 'archive')).toMatchObject({ glyph: 'archive' });
  } finally { repository.retire(); }
});

test('automatic replies keep the original configuration boundary and allow genuine later changes', () => {
  const change = (id: string, from: string, to: string) => ({
    id, role: 'event', timestamp: 1700000000000, metadata: {
      trigger_type: 'chat_configuration_changed', chat_change_kind: 'model',
      chat_change_from_id: 'mini', chat_change_to_id: 'mini',
      chat_change_reasoning_effort_from: from, chat_change_reasoning_effort_to: to,
    },
  });
  const reply = (id: string, effort: string, seed?: string) => ({
    id, role: 'assistant', content: 'Done', metadata: { model: 'mini', reasoning_effort: effort, trigger_seed_part_id: seed },
  });
  const history = [
    change('original', 'low', 'medium'), { id: 'prompt', role: 'user', content: 'Plan' }, reply('direct', 'medium'),
    { id: 'answered', role: 'event', metadata: { trigger_type: 'question_answered' } },
    reply('follow-up', 'low', 'hidden-question'),
  ];
  const entries = projectSavedConversationTimeline(history, 'conv_test', false);
  expect(previousTurnModel(entries)).toEqual({ id: 'mini', reasoningEffort: 'medium' });
  expect(entries.at(-1)?.model?.reasoningEffort).toBe('low');
  const restored = projectSavedConversationTimeline([
    ...history, change('echo', 'low', 'medium'), { id: 'next', role: 'user', content: 'Charts' },
    reply('charts', 'medium'), change('lower', 'medium', 'low'), reply('low', 'low'),
    change('raise-again', 'low', 'medium'),
  ], 'conv_test', false);
  expect(restored.map(entry => entry.id)).toEqual([
    'original', 'prompt', 'direct', 'answered', 'follow-up', 'next', 'charts', 'lower', 'low', 'raise-again',
  ]);
});

test('denied saved artifacts and attachments preserve HTTP status and leave other reads usable', async () => {
  const repository = createSdkChatRepository({
    client: { endpoint: 'https://example.invalid', auth: { headers: async () => ({ authorization: 'Bearer test' }) }, transport: { extra_headers: {}, timeout: 10 } },
    session: {},
    fetch: async input => {
      const url = new URL(String(input));
      if (url.pathname === '/api/v1/settings') return Response.json({ tenant_name: 'workspace', user_id: 'person', settings: {} });
      if (url.pathname.endsWith('/conversations/chat/artifacts')) return Response.json([{ id: 'thread' }, { id: 'private' }]);
      if (url.pathname.endsWith('/artifacts/private')) return Response.json({}, { status: 403 });
      if (url.pathname.endsWith('/artifacts/thread')) return Response.json({
        id: 'thread', conversation_id: 'chat', artifact_type: 'email_thread', content_hash: 'revision', content: { title: 'Renewal' }, state: {},
      });
      if (url.searchParams.get('artifact_id') === 'thread') {
        if (url.pathname.endsWith('/restricted/download')) return Response.json({}, { status: 403 });
        if (url.pathname.endsWith('/schedule/download')) return new Response('Approved');
      }
      throw Error(url.pathname);
    },
  });
  const signal = new AbortController().signal;
  try {
    await expect(repository.artifact!('chat', 'private', signal)).rejects.toMatchObject({ status_code: 403 });
    const thread = await repository.artifact!('chat', 'thread', signal);
    await expect(thread.loadFile!('restricted', signal)).rejects.toMatchObject({ status_code: 403 });
    expect(await (await thread.loadFile!('schedule', signal)).text()).toBe('Approved');
  } finally { repository.retire(); }
});
