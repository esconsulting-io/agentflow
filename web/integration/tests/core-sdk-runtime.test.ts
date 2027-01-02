import { once } from 'node:events';
import { createServer } from 'node:http';
import { expect, test } from 'vitest';
import {
  authenticatedFetch, cancelConversationRunApiV1RunsRunIdCancelPost,
  createClient, streamChatWithAgentApiV1AgentsAgentIdChatPost,
} from '@es-agentflow/sdk';

test('the published Core client refreshes, streams, disconnects, and cancels on the supported Node runtime', async () => {
  let token = 'expired';
  const requests: string[] = [];
  let closed!: () => void;
  const disconnected = new Promise<void>(resolve => { closed = resolve; });
  const server = createServer((request, response) => {
    const credential = request.headers.authorization;
    requests.push(`${request.method} ${request.url} ${credential}`);
    if (credential === 'Bearer expired') response.writeHead(401).end();
    else if (request.url === '/api/v1/agents/agent/chat') {
      response.once('close', closed);
      response.writeHead(200, { 'content-type': 'text/event-stream' });
      response.write('data: {"type":"delta","content":"hello"}\n\n');
    } else if (request.url === '/api/v1/runs/run/cancel') {
      response.writeHead(200, { 'content-type': 'application/json' }).end('{"success":true}');
    } else response.writeHead(404).end();
  });
  const controller = new AbortController();
  try {
    server.listen(0, '127.0.0.1');
    await once(server, 'listening');
    const address = server.address();
    if (!address || typeof address === 'string') throw Error('Expected a TCP listener');
    const client = createClient({
      baseUrl: `http://127.0.0.1:${address.port}`,
      fetch: authenticatedFetch({
        async headers() { return { authorization: 'Bearer ' + token }; },
        async refresh() { token = 'renewed'; },
      }),
    });
    const events = streamChatWithAgentApiV1AgentsAgentIdChatPost({
      client, path: { agent_id: 'agent' }, signal: controller.signal,
      body: { message: 'hello', message_id: 'message', stream: true },
    });
    expect((await events.next()).value).toMatchObject({ type: 'delta', content: 'hello' });
    controller.abort();
    expect((await events.next()).done).toBe(true);
    await disconnected;
    const { data } = await cancelConversationRunApiV1RunsRunIdCancelPost({
      client, path: { run_id: 'run' }, throwOnError: true,
    });
    expect(data.success).toBe(true);
    expect(requests).toEqual([
      'POST /api/v1/agents/agent/chat Bearer expired',
      'POST /api/v1/agents/agent/chat Bearer renewed',
      'POST /api/v1/runs/run/cancel Bearer renewed',
    ]);
  } finally {
    controller.abort();
    server.closeAllConnections();
    await new Promise<void>(resolve => server.close(() => resolve()));
  }
});
