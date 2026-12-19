import { createServer, type IncomingMessage, type ServerResponse } from "node:http";
import { Readable } from "node:stream";
import { pipeline } from "node:stream/promises";
import type { ReadableStream as NodeReadableStream } from "node:stream/web";
import worker, { authConflict, type Env } from "../src/worker.ts";
import { staticAssets } from "./static-assets.ts";

export interface NodeEnv extends Env {
  APP_ORIGIN?: string;
}

const connectionHeaders = ["connection", "keep-alive", "proxy-authenticate", "trailer", "transfer-encoding", "upgrade"];

function publicOrigin(value: string | undefined): string | null {
  if (!value) return null;
  const url = URL.canParse(value) ? new URL(value) : null;
  if (!url || !["http:", "https:"].includes(url.protocol) || url.href !== `${url.origin}/`) {
    throw new Error("APP_ORIGIN must be an http(s) origin without credentials, path, query or fragment.");
  }
  return url.origin;
}

function requestUrl(request: IncomingMessage, origin: string | null): URL | null {
  const host = request.headers.host ?? "";
  if (!request.url?.startsWith("/") || !/^(?:[A-Za-z0-9._-]+|\[[0-9A-Fa-f:.]+\])(?::\d{1,5})?$/.test(host)) return null;
  const url = `${origin ?? `http://${host}`}${request.url}`;
  return URL.canParse(url) ? new URL(url) : null;
}

function isWorkerRoute(pathname: string) {
  return pathname.startsWith("/api/") || pathname === "/.well-known/agentflow-cli.json";
}

function workerRequest(request: IncomingMessage, url: URL, signal: AbortSignal): Request {
  const headers = new Headers();
  for (const [name, values] of Object.entries(request.headersDistinct)) {
    for (const value of values ?? []) headers.append(name, value);
  }
  const bodyless = request.method === "GET" || request.method === "HEAD";
  const init: RequestInit & { duplex: "half" } = {
    method: request.method, headers, signal, duplex: "half",
    body: bodyless ? undefined : Readable.toWeb(request) as ReadableStream<Uint8Array>,
  };
  return new Request(url, init);
}

async function send(result: Response, request: IncomingMessage, response: ServerResponse) {
  const headers = new Headers(result.headers);
  for (const name of connectionHeaders) headers.delete(name);
  if (result.body && headers.has("content-encoding")) {
    headers.delete("content-encoding");
    headers.delete("content-length");
  }
  if (!request.complete) headers.set("Connection", "close");
  response.writeHead(result.status, Object.fromEntries(headers));
  if (!result.body) { response.end(); return; }
  response.flushHeaders();
  await pipeline(Readable.fromWeb(result.body as NodeReadableStream), response);
}

export function createNodeServer(env: NodeEnv, clientDirectory: string) {
  const origin = publicOrigin(env.APP_ORIGIN);
  const conflict = authConflict(env);
  if (conflict) throw new Error(conflict);
  const serveAsset = staticAssets(clientDirectory);

  async function handle(request: IncomingMessage, response: ServerResponse) {
    const url = requestUrl(request, origin);
    if (!url) { response.writeHead(400, { Connection: "close" }).end(); return; }
    if (request.method === "TRACE") { response.writeHead(405, { Connection: "close" }).end(); return; }
    const reading = request.method === "GET" || request.method === "HEAD";
    if (reading && url.pathname === "/healthz") {
      response.writeHead(200, { "Content-Type": "text/plain", "Cache-Control": "no-store" }).end(request.method === "HEAD" ? undefined : "ok");
      return;
    }
    if (reading && !isWorkerRoute(url.pathname)) { serveAsset(url.pathname, request, response); return; }
    const disconnected = new AbortController();
    response.once("close", () => { if (!response.writableFinished) disconnected.abort(); });
    try {
      await send(await worker.fetch(workerRequest(request, url, disconnected.signal), env), request, response);
    } catch (error) {
      if (disconnected.signal.aborted) return;
      console.error(`${request.method} ${url.pathname} failed: ${error instanceof Error ? error.name : "unknown error"}`);
      if (response.headersSent) response.destroy();
      else response.writeHead(500, { "Cache-Control": "no-store", Connection: "close" }).end();
    }
  }

  return createServer({ keepAliveTimeout: 75_000 }, (request, response) => void handle(request, response));
}
