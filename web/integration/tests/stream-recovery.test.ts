import { expect, test } from 'vitest';
import { createSdkChatRepository, projectExperimentTimeline } from '../src/lib/sdk-chat-repository.js';
import { createLiveChat, type ChatEntry } from '../src/lib/live-chat.js';
import { projectRecordedConversation, projectTimeline } from '../src/lib/live-chat-workspace-view.js';

const conversation = {
  id: 'saved',
  agent_id: 'agent',
  access_level: 'owner',
  creation_scope: { status: 'unknown' },
  latest_run_status: 'completed',
  owner_principal: null,
  title: 'Café',
};
const run = { id: 'r', conversation_id: 'saved', message_id: 'question', status: 'completed' };
const answer = { id: 'a', role: 'assistant', content: '{"answer":"yes"}', seq: 2 };

test.each(['approval', 'question'])('unavailable %s stops only the corresponding pending tool', type => {
  const start = { type: 'start', call_type: 'tool', parent_call_id: 'root', call_id: 'tool', call_name: 'create_resource' };
  const content = { id: 'request', tool_name: 'create_resource', arguments: {}, questions: [{ id: 'q', prompt: 'Where?', allow_freeform: true }] };
  const entries = projectExperimentTimeline({ ...answer, call_id: 'root', unifiedEvents: [
    start, { ...start, call_id: 'other' },
    type === 'approval' ? { type: 'approval_required', call_id: 'root', content: { ...content, call_id: 'tool' } }
      : { type: 'question_required', call_id: 'tool', content },
    { type: type === 'approval' ? 'approval_cancelled' : 'question_timeout', call_id: 'root', content: { id: 'request' } },
  ] }, 'saved');
  const project = () => projectRecordedConversation({
    id: 'saved', title: 'Chat', agentId: 'agent', agentName: 'Assistant', active: false, entries,
  }, { part: 'activity' });
  expect(project()).toMatchObject([
    { kind: 'activity-group', children: [
      { value: { activity: { status: 'incomplete', statusLabel: 'Unavailable' } } },
      { value: { activity: { status: 'pending' } } },
    ] },
    { value: { state: 'unavailable' } },
  ]);
  const tool = entries.find(entry => entry.id === 'tool')!;
  const request = entries.find(entry => entry.interaction)!.interaction!;
  request.state = 'open';
  tool.progress = { message: 'Working' };
  tool.partial = { text: 'Preparing' };
  expect(project()[0]).toMatchObject({ children: [
    { value: { activity: { status: 'incomplete', live: undefined }, preview: undefined } }, {},
  ] });
  tool.status = 'completed';
  expect(project()[0]).toMatchObject({ children: [{ value: { activity: { status: 'completed' } } }, {}] });
});

function repository(fetch: typeof globalThis.fetch, structured = false, savedAnswer = () => answer) {
  return createSdkChatRepository({
    session: {},
    client: {
      endpoint: 'https://fixture.invalid',
      auth: { headers: async () => ({ authorization: 'Bearer fixture' }) },
      transport: { extra_headers: {}, timeout: 10 },
    },
    responseFormat: structured ? { type: 'json_object' } : undefined,
    fetch: async (input, init) => {
      const path = new URL(String(input)).pathname;
      if (path.endsWith('/settings'))
        return Response.json({ tenant_name: 'workspace', user_id: 'person', settings: {} });
      if (path.endsWith('/saved')) return Response.json(conversation);
      if (path.endsWith('/timeline')) return Response.json({ conversation, messages: [savedAnswer()], markers: [] });
      if (path.endsWith('/runs')) return Response.json({ runs: [run], total: 1 });
      return fetch(input, init);
    },
  });
}
const line = (value: unknown) => 'data: ' + JSON.stringify(value) + '\n\n';
const headers = { 'content-type': 'text/event-stream' };

test('compaction temporarily replaces the reply spinner copy without creating a tool row', async () => {
  const frames = ['compacting', 'resuming'].map((phase, seq) => ({
    type: 'delta', call_id: 'root', root_call_id: 'root', parent_call_id: null, seq: seq + 1,
    metadata: { content_type: 'tool_progress', live_output: true, show_in_timeline: false, show_in_panel: false },
    content: { type: 'tool_progress', phase, status: phase === 'compacting' ? 'Summarizing earlier messages' : 'Continuing the response' },
  }));
  const repo = repository(async () => new Response([...frames, {
    type: 'end', call_id: 'root', root_call_id: 'root', seq: 3, content: { result: 'Done' },
  }].map(line).join(''), { headers }));
  const updates: ChatEntry[] = [];
  try {
    await repo.send('saved', 'Question',
      { agentId: 'agent', messageId: 'question', create: false, signal: new AbortController().signal },
      entry => updates.push(entry), () => {});
    const rows = updates.filter(entry => entry.status === 'pending').map(entry => projectRecordedConversation({
      id: 'saved', title: 'Chat', agentId: 'agent', agentName: 'Assistant', active: true, entries: [entry],
    }, {}));
    expect(rows).toMatchObject([
      [{ kind: 'main-agent-turn', value: { live: { message: 'Summarizing earlier messages' } } }],
      [{ kind: 'main-agent-turn', value: { live: { message: expect.not.stringContaining('Summarizing') } } }],
    ]);
  } finally {
    repo.retire();
  }
});

test.each([429,503])('handles a %i without replaying the artifact request',async status=>{
  const posts: Record<string,unknown>[]=[];
  const repo=repository(async(_,init)=>{
    posts.push(JSON.parse(String(init?.body)));
    return Response.json({detail:'Unavailable'},{status});
  });
  try{
    const task=repo.send('saved','Make a map artifact',{agentId:'agent',messageId:'question',create:false,signal:new AbortController().signal},()=>{},()=>{});
    if(status===429)await expect(task).rejects.toThrow('draft has been retained');
    else expect((await task).entries.map(entry=>entry.text)).toEqual([answer.content]);
    expect(posts).toMatchObject([{message:'Make a map artifact',prompt_blocks:[{name:'chat_artifact_delivery',scope:'turn'}]}]);
  }finally{repo.retire();}
});

test('saved search fetches only the requested page and passes literal title and attention filters', async () => {
  const requests: URL[] = [];
  const repo = repository(async (input) => {
    const url = new URL(String(input));
    requests.push(url);
    const more = !url.searchParams.has('cursor');
    return Response.json({
      conversations: [{ ...conversation, id: more ? 'first' : 'second', attention_status: 'needs_reply' }],
      has_more: more,
      next_cursor: more ? 'page-2' : null,
    });
  });
  const chat = createLiveChat(
    repo,
    () => {},
    () => 'new'
  );
  try {
    await chat.searchConversations('Café', 'needs_reply');
    expect(requests).toHaveLength(1);
    expect(Object.fromEntries(requests[0].searchParams)).toMatchObject({
      title_query: 'Café',
      attention_status: 'needs_reply',
      limit: '50',
    });
    expect(chat.visibleConversations().map((item) => item.id)).toEqual(['first']);
    expect(chat.searchMore).toBe('available');
    await chat.loadSearch(true);
    expect(requests[1].searchParams.get('cursor')).toBe('page-2');
    expect(chat.visibleConversations().map((item) => item.id)).toEqual(['first', 'second']);
    expect(chat.searchMore).toBeUndefined();
  } finally {
    chat.dispose();
  }
});

test('recovery accepts Core status patches, deduplicates replays and follows late title changes', async () => {
  const message = { ...answer, content: 'partial' };
  const snapshot = {
    conversation,
    messages: [message],
    runs: [run, { ...run, id: 'old', status: 'cancelled' }],
    active_run_ids: [],
    markers: [],
    is_active: false,
    cursor: { max_seq: 2 },
  };
  const event = { conversation_id: 'saved', seq: 2 };
  const patch = {
    id: 'a',
    part_type: 'agent_text',
    seq: 2,
    status: 'completed',
    feedback: 'thumbs_up',
    feedback_updated_at: null,
  };
  const update = {
    ...event,
    type: 'conversation_update',
    event_id: 'two',
    content: {
      conversation_id: 'saved',
      delta: {
        ...snapshot,
        conversation: { ...conversation, title: 'Late title' },
        changed_parts: [patch],
        removed_message_ids: [],
        removed_part_ids: [],
        messages: [answer],
      },
    },
  };
  let opens = 0;
  const repo = repository(async () => {
    opens++;
    return new Response(
      [
        { ...event, type: 'conversation_snapshot', event_id: 'one', content: snapshot },
        update,
        update,
        {
          ...event,
          type: 'conversation_stream_complete',
          event_id: 'two:complete',
          content: { conversation_id: 'saved' },
        },
      ]
        .map(line)
        .join(''),
      { headers }
    );
  });
  try {
    const views = await Array.fromAsync(repo.followSaved!('saved', new AbortController().signal));
    expect(views.map((view) => view.conversation.title)).toEqual(['Café', 'Late title']);
    expect(views[1].entries.map((item) => item.text)).toEqual([answer.content]);
    expect(opens).toBe(1);
  } finally {
    repo.retire();
  }
});

test.each([answer.content, 'Policy declined.', '{"refused":true}'])(
  'draft is replaced by the final message %s',
  async (final) => {
    let controller!: ReadableStreamDefaultController<Uint8Array>;
    const stream = new ReadableStream<Uint8Array>({
      start(c) {
        controller = c;
      },
    });
    const post = Promise.withResolvers<unknown>();
    const draft = Promise.withResolvers<ChatEntry>();
    const repo = repository(async (_, init) => {
      post.resolve(JSON.parse(String(init?.body)));
      return new Response(stream, { headers });
    }, true, () => ({ ...answer, content: final }));
    const chat = createLiveChat(
      repo,
      () => {},
      () => 'new'
    );
    chat.newConversation();
    const entries: ChatEntry[] = [];
    const task = repo.send(
      'saved',
      'Question',
      { agentId: 'agent', messageId: 'question', create: false, signal: new AbortController().signal },
      (entry) => {
        entries.push(entry);
        if (entry.structuredPreview) draft.resolve(entry);
      },
      () => {}
    );
    const emit = (content: unknown, seq: number, type = 'delta') =>
      controller.enqueue(
        new TextEncoder().encode(
          line({
            type,
            content,
            seq,
            call_id: 'root',
            root_call_id: 'root',
            parent_call_id: null,
            metadata: {
              role: 'agent',
              ...(seq >= 2 && final !== answer.content
                ? { terminal_outcome: 'blocked', guardrail_block: true }
                : {}),
            },
          })
        )
      );
    try {
      expect(await post.promise).toMatchObject({
        response_format: { type: 'json_object' },
        structured_preview: true,
        stream: true,
      });
      emit({ type: 'structured_preview', generation: 1, fragment: '{"answer":"ye' }, 1);
      const partial = await draft.promise;
      expect(partial.text).toBe('');
      const rows = projectTimeline({ ...chat.active!, entries: [partial] });
      expect(JSON.stringify(rows)).toContain('Draft JSON');
      emit(final, 2);
      emit({ result: final }, 3, 'end');
      controller.close();
      const saved = await task;
      expect(entries.at(-1)?.structuredPreview).toBeUndefined();
      expect(entries.some((entry) => entry.text === final && !entry.structuredPreview)).toBe(true);
      expect(saved.entries.map((entry) => entry.text)).toEqual([final]);
    } finally {
      chat.dispose();
    }
  }
);

test('a new search cancels the prior read and ignores stale results', async () => {
  const started = Promise.withResolvers<AbortSignal>();
  const late = Promise.withResolvers<Response>();
  const repo = repository(async (input, init) => {
    const query = new URL(String(input)).searchParams.get('title_query');
    if (query === 'old') {
      started.resolve(init!.signal!);
      return late.promise;
    }
    return Response.json({ conversations: [conversation], has_more: false, next_cursor: null });
  });
  const chat = createLiveChat(
    repo,
    () => {},
    () => 'new'
  );
  try {
    const first = chat.searchConversations('old');
    const signal = await started.promise;
    await chat.searchConversations('Café');
    expect(signal.aborted).toBe(true);
    late.resolve(Response.json({ conversations: [], has_more: false, next_cursor: null }));
    await first;
    expect(chat.visibleConversations().map((x) => x.id)).toEqual(['saved']);
  } finally {
    chat.dispose();
  }
});

test('a dropped chat stream resumes from saved events without sending the question twice', async () => {
  const requests: string[] = [];
  const repo = repository(async (input, init) => {
    requests.push(init?.method ?? 'GET');
    if (init?.method === 'POST') {
      return new Response(
        line({
          type: 'delta',
          seq: 1,
          content: 'partial',
          call_id: 'root',
          root_call_id: 'root',
          parent_call_id: null,
          metadata: {
            role: 'agent',
            ...(seq >= 2 && final !== answer.content
              ? { terminal_outcome: 'blocked', guardrail_block: true }
              : {}),
          },
        }),
        { headers }
      );
    }
    expect(String(input)).toContain('/saved/stream');
    const snapshot = {
      conversation,
      messages: [answer],
      runs: [run],
      active_run_ids: [],
      markers: [],
      is_active: false,
      cursor: { max_seq: 2 },
    };
    const base = { conversation_id: 'saved', seq: 2 };
    return new Response(
      [
        { ...base, type: 'conversation_snapshot', event_id: 'first', content: snapshot },
        {
          ...base,
          type: 'conversation_stream_complete',
          event_id: 'last',
          content: { conversation_id: 'saved' },
        },
      ]
        .map(line)
        .join(''),
      { headers }
    );
  });
  try {
    const saved = await repo.send(
      'saved',
      'Question',
      { agentId: 'agent', messageId: 'question', create: false, signal: new AbortController().signal },
      () => {},
      () => {}
    );
    expect(requests).toEqual(['POST', 'GET']);
    expect(saved.entries.map((entry) => entry.text)).toEqual([answer.content]);
  } finally {
    repo.retire();
  }
});

test('recovery budgets consecutive disconnects and resumes from each new cursor', async () => {
  const cursors: (string | null)[] = [];
  const repo = repository(async (input) => {
    cursors.push(new URL(String(input)).searchParams.get('cursor'));
    const id = String(cursors.length);
    const event = { conversation_id: 'saved', seq: cursors.length, event_id: id };
    return new Response(
      line(
        cursors.length === 6
          ? { ...event, type: 'conversation_stream_complete', content: { conversation_id: 'saved' } }
          : {
              ...event,
              type: 'conversation_snapshot',
              content: {
                conversation: { ...conversation, title: id },
                messages: [answer],
                runs: [run],
                active_run_ids: [],
                markers: [],
                is_active: false,
                cursor: { max_seq: cursors.length },
              },
            }
      ),
      { headers }
    );
  });
  try {
    const views = await Array.fromAsync(repo.followSaved!('saved', new AbortController().signal));
    expect(views.map((view) => view.conversation.title)).toEqual(['1', '2', '3', '4', '5']);
    expect(cursors).toEqual([null, '1', '2', '3', '4', '5']);
  } finally {
    repo.retire();
  }
}, 10000);

test('a saved nonblocking question stays open until a response and never reopens after skip or answer', async () => {
  let status: 'pending' | 'skipped' | 'answered' = 'pending';
  const submissions: unknown[] = [];
  const repo = repository(async (input, init) => {
    expect(new URL(String(input)).pathname).toBe('/api/v1/questions/q1/respond');
    submissions.push(JSON.parse(String(init?.body)));
    status = 'skipped';
    return Response.json({ success: true, question_id: 'q1', responder: 'person', status });
  }, false, () => {
    const content = {
      id: 'q1', wait_for_answer: false, status,
      questions: [{ id: 'recipient', prompt: 'Which Dana?', allow_freeform: true }],
      answers: status === 'pending' ? null : status === 'skipped' ? {} : { recipient: 'Dana Smith' },
    };
    const unifiedEvents = [{ type: 'question_required', call_id: 'ask', content }];
    return { ...answer, call_id: 'root', unifiedEvents };
  });
  const signal = new AbortController().signal;
  async function readQuestion() {
    const snapshot = await repo.load('saved', signal);
    const request = snapshot.entries.find(entry => entry.id === 'question:q1')?.interaction;
    if (request?.type !== 'question') throw Error('Missing question');
    return request;
  }
  const chat = createLiveChat(repo, () => {});
  try {
    await chat.openConversation('saved');
    const question = () => chat.active!.entries.find(entry => entry.id === 'question:q1')?.interaction;
    expect(question()?.state).toBe('open');
    chat.active!.busy = true;
    await chat.respondToInteraction('question:q1', { type: 'question', answers: {} });
    expect(question()?.state).toBe('skipped');
    await chat.respondToInteraction('question:q1', { type: 'question', answers: { recipient: 'Too late' } });
    expect(submissions).toEqual([{ answers: {} }]);
    expect((await readQuestion()).state).toBe('skipped');
    status = 'answered';
    expect(await readQuestion()).toMatchObject({ state: 'answered', answers: { recipient: 'Dana Smith' } });
  } finally {
    chat.dispose();
  }
});
