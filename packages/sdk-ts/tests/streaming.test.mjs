import { test } from "node:test";
import assert from "node:assert/strict";
import {
  createClient,
  chatWithAgentApiV1AgentsAgentIdChatPost as receipt,
  streamChatWithAgentApiV1AgentsAgentIdChatPost as chat,
  streamConversationUpdatesApiV1ConversationsConversationIdStreamGet as watch,
  StructuredOutputReader,
  ConversationRecovery,
} from "@es-agentflow/sdk";

const client = (fetch) => createClient({ baseUrl: "https://fixture.invalid", fetch });
const options = { path: { agent_id: "agent" }, body: { message: "Hello" } };
const sse = (body) => new Response(body, { headers: { "Content-Type": "text/event-stream" } });
const data = (event) => "data: " + JSON.stringify(event) + "\r\n\r\n";
test("chat delivery controls the actual request and rejects contradictory modes before execution", async () => {
  const calls = [];
  const api = client(async (request) => {
    const { stream } = await request.json();
    calls.push(stream);
    return stream ? sse(data({ type: "end", call_id: "a" })) : Response.json({ success: true });
  });
  const input = { ...options, client: api };
  assert.equal((await receipt(input)).data.success, true);
  assert.equal((await Array.fromAsync(chat(input)))[0].type, "end");
  assert.throws(() => receipt({ ...input, body: { ...input.body, stream: true } }), /Incorrect/);
  await assert.rejects(
    Array.fromAsync(chat({ ...input, body: { ...input.body, stream: false } })),
    /Incorrect/,
  );
  await assert.rejects(
    Array.fromAsync(
      chat({ ...input, body: { ...input.body, callback_url: "https://callback.invalid" } }),
    ),
    /callback/,
  );
  assert.throws(
    () => receipt({ ...input, body: { ...input.body, structured_preview: true } }),
    /require streaming/,
  );
  await assert.rejects(
    receipt({
      ...options,
      throwOnError: true,
      client: client(async () => sse("{}")),
    }),
    /Expected application\/json/,
  );
  assert.deepEqual(calls, [false, true]);
});
test("watch surfaces permanent and exhausted errors, aborts backoff and retries only transient reads", async () => {
  for (const [status, expected] of [
    [404, 1],
    [503, 3],
  ]) {
    let calls = 0;
    const { stream } = await watch({
      client: client(async () => {
        calls++;
        return Response.json({ detail: "oops" }, { status });
      }),
      path: { conversation_id: "c" },
      sseSleepFn: async () => {},
    });
    await assert.rejects(Array.fromAsync(stream), { status, detail: { detail: "oops" } });
    assert.equal(calls, expected);
  }
  const abort = new AbortController();
  const { stream } = await watch({
    client: client(async () => new Response("", { status: 429 })),
    path: { conversation_id: "c" },
    signal: abort.signal,
    sseSleepFn: () => {
      abort.abort();
      return new Promise(() => {});
    },
  });
  assert.deepEqual(await Array.fromAsync(stream), []);
});
test("invalid, truncated or non-SSE responses fail without replaying POST", async () => {
  for (const response of [
    sse(
      data({ type: "delta", content: "partial" }) +
        data({ type: "end", call_id: "child", parent_call_id: "root" }),
    ),
    sse(data({})),
    sse("data: nope\n\n"),
    sse('data: {"type":'),
    Response.json({}),
    new Response("", { status: 503 }),
  ]) {
    let calls = 0;
    await assert.rejects(
      Array.fromAsync(
        chat({
          ...options,
          client: client(async () => {
            calls++;
            return response;
          }),
        }),
      ),
    );
    assert.equal(calls, 1);
  }
});
test("structured previews survive split UTF-8, reset on repair, and yield the canonical object", async () => {
  const draft = (generation, fragment) => ({
    type: "delta",
    call_id: "a",
    content: { type: "structured_preview", generation, fragment },
  });
  const bytes = new TextEncoder().encode(
    [
      draft(1, '{"bad":false,'),
      draft(2, '{"a":["é,}",'),
      draft(2, '1],"b":'),
      {
        type: "delta",
        call_id: "a",
        metadata: { structured_result: true },
        content: '{"a":["é,}",1],"b":2}',
      },
      { type: "end", call_id: "a" },
    ]
      .map(data)
      .join(""),
  );
  const response = sse(
    new ReadableStream({
      start(c) {
        for (const b of bytes) c.enqueue(Uint8Array.of(b));
        c.close();
      },
    }),
  );
  const reader = new StructuredOutputReader();
  const values = await Array.fromAsync(
    chat({ ...options, client: client(async () => response) }),
    (e) => reader.read(e),
  );
  assert.deepEqual(
    values.filter(Boolean).map((v) => v.fields ?? v.value),
    [{ bad: false }, {}, { a: ["é,}", 1] }, { a: ["é,}", 1], b: 2 }],
  );
  assert.equal(values.at(-2).status, "validated");
});
test("same-sequence status patches and late titles survive replay after an old cancelled run", () => {
  const recovery = new ConversationRecovery("c");
  const base = { conversation_id: "c", seq: 1 };
  const content = {
    conversation: { id: "c" },
    messages: [{ id: "m", content: "Hi" }],
    runs: [{ status: "completed" }, { status: "cancelled" }],
    is_active: false,
  };
  const initial = recovery.apply({
    ...base,
    event_id: "one",
    type: "conversation_snapshot",
    content,
  });
  assert.equal(initial.latestRunStatus, "completed");
  assert.equal(initial.complete, false);
  const update = {
    ...base,
    event_id: "two",
    type: "conversation_update",
    content: {
      conversation_id: "c",
      delta: {
        ...content,
        conversation: { id: "c", title: "Late" },
        messages: [],
        removed_message_ids: [],
        changed_parts: [
          {
            id: "m",
            seq: 1,
            part_type: "agent_text",
            status: "completed",
            feedback: null,
            feedback_updated_at: null,
          },
        ],
      },
    },
  };
  const result = recovery.apply(update);
  assert.equal(result.snapshot.conversation.title, "Late");
  assert.equal(result.snapshot.messages, content.messages);
  assert.equal(recovery.apply(update), undefined);
  assert.equal(
    recovery.apply({ ...base, event_id: "two:complete", type: "conversation_stream_complete" })
      .complete,
    true,
  );
});

test("blocked text and JSON replacements never become validated answers", () => {
  const reader = new StructuredOutputReader();
  const root = { type: "delta", call_id: "a" };
  for (const content of ["Policy declined.", '{"other":true}']) {
    assert.deepEqual(reader.read({ ...root, content, metadata: { terminal_outcome: "blocked" } }), {
      status: "blocked",
      message: content,
    });
    assert.equal(reader.read({ ...root, content }), undefined);
  }
});
test("preview fields are immutable across fragments including unusual property names", () => {
  const reader = new StructuredOutputReader();
  const read = (fragment) =>
    reader.read({
      type: "delta",
      call_id: "a",
      content: { type: "structured_preview", generation: 1, fragment },
    });
  const before = read('{"a":1,');
  const after = read('"__proto__":2,"b":3}');
  assert.deepEqual(before.fields, { a: 1 });
  assert.deepEqual(after.fields, { a: 1, ["__proto__"]: 2, b: 3 });
});
