import assert from "node:assert/strict";
import { once } from "node:events";
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { createServer, request as httpRequest, type IncomingHttpHeaders, type RequestListener, type Server } from "node:http";
import type { AddressInfo } from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test, type TestContext } from "node:test";
import { gzipSync } from "node:zlib";
import { createNodeServer, type NodeEnv } from "../server/node-server.ts";

const authorized = { Authorization: "Bearer real-user-token" };

async function listen(t: TestContext, server: Server) {
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(() => { server.closeAllConnections(); server.close(); });
  return (server.address() as AddressInfo).port;
}

async function start(t: TestContext, upstream: RequestListener, override: NodeEnv = {}) {
  const client = mkdtempSync(join(tmpdir(), "web-client-"));
  t.after(() => rmSync(client, { recursive: true }));
  mkdirSync(join(client, "assets"));
  writeFileSync(join(client, "index.html"), "<title>app</title>");
  writeFileSync(join(client, "assets/app-hash.js"), "export {};");
  const env: NodeEnv = {
    APP_PREVIEW_MODE: "false", AUTH_PROVIDER: "auth0", AUTH0_AUDIENCE: "https://api.example.com",
    AUTH0_CLIENT_ID: "client", AUTH0_DOMAIN: "login.example.com",
    AGENTFLOW_API_URL: `http://127.0.0.1:${await listen(t, createServer(upstream))}`, AGENTFLOW_ALLOW_INSECURE_UPSTREAM: "true",
    ...override,
  };
  const port = await listen(t, createNodeServer(env, client));
  async function send(path: string, { method = "GET", headers = {}, body }: { method?: string; headers?: Record<string, string>; body?: string } = {}) {
    const outgoing = httpRequest({ host: "127.0.0.1", port, path, method, headers });
    outgoing.end(body);
    const [response] = await once(outgoing, "response");
    const chunks: Buffer[] = [];
    for await (const chunk of response) chunks.push(chunk);
    return { status: response.statusCode as number, headers: response.headers as IncomingHttpHeaders, body: Buffer.concat(chunks).toString() };
  }
  return { port, send };
}

const unreachable: RequestListener = request => { throw new Error(`unexpected upstream request ${request.url}`); };

test("the Node server forwards only allowed headers and the body, and hardens the upstream response", async t => {
  const received: { method?: string; url?: string; headers: IncomingHttpHeaders; body: string }[] = [];
  const { send } = await start(t, async (request, response) => {
    let body = "";
    for await (const chunk of request) body += chunk;
    received.push({ method: request.method, url: request.url, headers: request.headers, body });
    response.writeHead(302, { Location: "https://elsewhere.example.com/", "Set-Cookie": "session=secret",
      "Cache-Control": "public", "Content-Encoding": "gzip", ETag: '"3"' }).end(gzipSync("moved"));
  }, { AGENTFLOW_TENANT_MODE: "fixed", AGENTFLOW_TENANT: "pinned" });
  const result = await send("/api/agentflow/api/v1/agents?limit=2", { method: "POST", body: '{"name":"x"}', headers: {
    ...authorized, "Content-Type": "application/json", "If-Match": "3", Cookie: "session=secret", "snc-userid": "forged",
    "x-agentflow-tenant": "other", "x-agentflow-scope-admin": "true", "x-forwarded-for": "10.0.0.1", "x-untrusted": "value",
  } });
  assert.equal(received.length, 1);
  const [{ method, url, headers, body }] = received;
  assert.deepEqual([method, url, body], ["POST", "/api/v1/agents?limit=2", '{"name":"x"}']);
  assert.deepEqual([headers.authorization, headers["content-type"], headers["if-match"], headers["x-agentflow-tenant"]],
    [authorized.Authorization, "application/json", "3", "pinned"]);
  for (const name of ["cookie", "snc-userid", "x-agentflow-scope-admin", "x-forwarded-for", "x-untrusted"]) assert.equal(headers[name], undefined, name);
  assert.equal(result.status, 302);
  assert.equal(result.body, "moved");
  assert.equal(result.headers.location, "https://elsewhere.example.com/");
  assert.equal(result.headers.etag, '"3"');
  assert.equal(result.headers["cache-control"], "no-store");
  assert.equal(result.headers["x-content-type-options"], "nosniff");
  assert.equal(result.headers["set-cookie"], undefined);
  assert.equal(result.headers["content-encoding"], undefined);
});

test("the Node server sends each event as it arrives and stops the upstream request when the client leaves", { timeout: 10_000 }, async t => {
  let upstreamClosed!: () => void;
  const closed = new Promise<void>(resolve => { upstreamClosed = resolve; });
  let sendEvent!: (text: string) => void;
  const { port } = await start(t, (_request, response) => {
    response.once("close", upstreamClosed);
    response.writeHead(200, { "Content-Type": "text/event-stream" }).flushHeaders();
    sendEvent = text => response.write(`data: ${text}\n\n`);
  });
  const controller = new AbortController();
  const response = await fetch(`http://127.0.0.1:${port}/api/agentflow/api/v1/events`, { headers: authorized, signal: controller.signal });
  assert.equal(response.headers.get("content-type"), "text/event-stream");
  const reader = response.body!.getReader();
  for (const text of ["one", "two"]) {
    sendEvent(text);
    assert.equal(new TextDecoder().decode((await reader.read()).value), `data: ${text}\n\n`);
  }
  controller.abort();
  await closed;
});

test("the Node server cancels an upstream request that has not answered when the client leaves", { timeout: 10_000 }, async t => {
  let received!: () => void, cancelled!: () => void;
  const arrival = new Promise<void>(resolve => { received = resolve; });
  const cancellation = new Promise<void>(resolve => { cancelled = resolve; });
  const { port } = await start(t, (_request, response) => { response.once("close", cancelled); received(); });
  const controller = new AbortController();
  const pending = fetch(`http://127.0.0.1:${port}/api/agentflow/api/v1/agents`, { headers: authorized, signal: controller.signal });
  await arrival;
  controller.abort();
  await assert.rejects(pending, { name: "AbortError" });
  await cancellation;
});

test("the Node server refuses paths, targets, hosts and methods that could reach other upstream routes", async t => {
  const { send } = await start(t, unreachable);
  for (const path of ["/api/agentflow/api/v1/../admin", "/api/agentflow/api/v1/%2e%2e/admin", "/api/agentflow/api/v1/a%2fb",
    "/api/agentflow/api/v1/a%5cb", "/api/agentflow/api/v1/%ZZ", "/api/agentflow/health", "/api/other"]) {
    const result = await send(path, { headers: authorized });
    assert.equal(result.status, 404, path);
    assert.equal(JSON.parse(result.body).error, "not_found", path);
  }
  assert.equal((await send("http://evil.example.com/api/agentflow/api/v1/agents", { headers: authorized })).status, 400);
  assert.equal((await send("/ignored", { headers: { ...authorized, Host: "x/api/agentflow/api/v1/agents?" } })).status, 400);
  assert.equal((await send("/api/agentflow/api/v1/agents")).status, 401);
  assert.equal((await send("/api/agentflow/api/v1/agents", { method: "OPTIONS", headers: authorized })).status, 405);
  assert.equal((await send("/api/agentflow/api/v1/agents", { method: "TRACE", headers: authorized })).status, 405);
});

test("the Node server serves health, assets and the app shell beside the Worker routes", async t => {
  const { send } = await start(t, unreachable, { APP_ORIGIN: "https://agentflow.example.com", AUTH_CLAIM_NAMESPACE: "https://tokens.example.com/" });
  assert.equal((await send("/healthz")).status, 200);
  const runtime = JSON.parse((await send("/api/runtime-config")).body);
  assert.equal(runtime.mode, "live");
  assert.equal(runtime.auth.claimNamespace, "https://tokens.example.com/");
  assert.equal(JSON.parse((await send("/.well-known/agentflow-cli.json")).body).endpoint, "https://agentflow.example.com/api/agentflow");
  const script = await send("/assets/app-hash.js");
  assert.equal(script.body, "export {};");
  assert.equal(script.headers["content-type"], "text/javascript; charset=utf-8");
  assert.equal(script.headers["cache-control"], "public, max-age=31536000, immutable");
  for (const path of ["/", "/configuration/agents", "/../../etc/passwd", "/%2e%2e%2fetc%2fpasswd", "/%ZZ"]) {
    const page = await send(path);
    assert.equal(page.status, 200, path);
    assert.equal(page.body, "<title>app</title>", path);
    assert.equal(page.headers["cache-control"], "no-cache", path);
  }
  const { etag } = (await send("/")).headers;
  assert.equal((await send("/", { headers: { "If-None-Match": etag! } })).status, 304);
  assert.equal((await send("/configuration/agents", { method: "POST" })).status, 404);
});

test("the Node server refuses to start with an APP_ORIGIN that is not an origin", () => {
  for (const APP_ORIGIN of ["agentflow.example.com", "https://agentflow.example.com/app", "https://user:secret@agentflow.example.com"]) {
    assert.throws(() => createNodeServer({ APP_ORIGIN }, "unused"), /APP_ORIGIN must be an http\(s\) origin/);
  }
});

test("the Node server does not start with both AUTH0_* and OIDC_* settings", () => {
  assert.throws(() => createNodeServer({ AUTH0_DOMAIN: "login.example.com", OIDC_ISSUER: "https://sso.example.com" }, "unused"),
    /AUTH0_DOMAIN and OIDC_ISSUER are both set/);
});
