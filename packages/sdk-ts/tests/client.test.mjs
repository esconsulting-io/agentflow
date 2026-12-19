import assert from "node:assert/strict";
import { once } from "node:events";
import { createServer } from "node:http";
import { test } from "node:test";
import {
  authenticatedFetch,
  cancelConversationRunApiV1RunsRunIdCancelPost,
  createClient,
  streamChatWithAgentApiV1AgentsAgentIdChatPost,
  UserBearer,
} from "@es-agentflow/sdk";

test(
  "refreshes before the first chat event, aborts the stream, and cancels the run",
  { timeout: 8000 },
  async (t) => {
    const attempts = [];
    const event = { type: "delta", call_id: "root", content: "first", metadata: {} };
    const abort = new AbortController();
    let disconnected;
    const closed = new Promise((resolve) => {
      disconnected = resolve;
    });
    const server = createServer(async (req, res) => {
      let body = "";
      for await (const chunk of req) body += chunk;
      attempts.push([req.url, req.headers.authorization, body]);
      if (req.headers.authorization === "Bearer expired") {
        res.writeHead(401).end();
      } else if (req.url.endsWith("/chat")) {
        res.writeHead(200, { "Content-Type": "text/event-stream" });
        res.on("close", disconnected);
        res.write(`data: ${JSON.stringify(event)}\n\n`);
      } else if (req.url.endsWith("/cancel")) {
        res
          .writeHead(200, { "Content-Type": "application/json" })
          .end(JSON.stringify({ run_id: "run-1", status: "cancelled" }));
      } else res.writeHead(404).end();
    });
    server.listen(0, "127.0.0.1");
    await once(server, "listening");
    t.after(() => {
      server.closeAllConnections();
      server.close();
    });
    let refreshes = 0;
    const bearer = new UserBearer({
      token: "expired",
      refresh_token: "first-token",
      client_id: "cli",
      token_url: "https://issuer.test/oauth/token",
      async fetch(url, init) {
        assert.equal(url, "https://issuer.test/oauth/token");
        assert.deepEqual(Object.fromEntries(new URLSearchParams(String(init.body))), {
          grant_type: "refresh_token",
          refresh_token: "first-token",
          client_id: "cli",
        });
        refreshes++;
        return Response.json({ access_token: "fresh", refresh_token: "rotated" });
      },
    });
    const client = createClient({
      baseUrl: `http://127.0.0.1:${server.address().port}`,
      fetch: authenticatedFetch(bearer),
    });
    const body = { message: "hello", message_id: "m", stream: true };
    const stream = streamChatWithAgentApiV1AgentsAgentIdChatPost({
      client,
      path: { agent_id: "a" },
      body,
      signal: abort.signal,
    });
    assert.deepEqual((await stream.next()).value, event);
    abort.abort();
    assert.equal((await stream.next()).done, true);
    await closed;
    const { data } = await cancelConversationRunApiV1RunsRunIdCancelPost({
      client,
      path: { run_id: "run-1" },
      throwOnError: true,
    });
    assert.equal(data.status, "cancelled");
    assert.deepEqual(attempts, [
      ["/api/v1/agents/a/chat", "Bearer expired", JSON.stringify(body)],
      ["/api/v1/agents/a/chat", "Bearer fresh", JSON.stringify(body)],
      ["/api/v1/runs/run-1/cancel", "Bearer fresh", ""],
    ]);
    assert.equal(refreshes, 1);
    assert.equal(bearer.refresh_token, "rotated");
  },
);
