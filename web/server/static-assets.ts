import { createHash } from "node:crypto";
import { readdirSync, readFileSync } from "node:fs";
import type { IncomingMessage, ServerResponse } from "node:http";
import { extname, join, relative, sep } from "node:path";

const contentTypes: Record<string, string> = {
  ".css": "text/css; charset=utf-8",
  ".html": "text/html; charset=utf-8",
  ".js": "text/javascript; charset=utf-8",
  ".json": "application/json",
  ".mjs": "text/javascript; charset=utf-8",
  ".svg": "image/svg+xml",
  ".ttf": "font/ttf",
  ".txt": "text/plain; charset=utf-8",
  ".wasm": "application/wasm",
  ".woff2": "font/woff2",
};

interface Asset { body: Buffer; headers: Record<string, string> }

export function staticAssets(directory: string) {
  const assets = new Map<string, Asset>();
  for (const entry of readdirSync(directory, { recursive: true, withFileTypes: true })) {
    if (!entry.isFile()) continue;
    const file = join(entry.parentPath, entry.name);
    const path = `/${relative(directory, file).split(sep).join("/")}`;
    const body = readFileSync(file);
    assets.set(path, { body, headers: {
      "Content-Type": contentTypes[extname(file)] ?? "application/octet-stream",
      "Content-Length": String(body.length),
      "Cache-Control": path.startsWith("/assets/") ? "public, max-age=31536000, immutable" : "no-cache",
      "ETag": `"${createHash("sha256").update(body).digest("base64url")}"`,
      "X-Content-Type-Options": "nosniff",
    } });
  }
  const index = assets.get("/index.html");
  if (!index) throw new Error(`No index.html in ${directory}. Run pnpm build:node first.`);

  return function serve(pathname: string, request: IncomingMessage, response: ServerResponse) {
    let path: string;
    try { path = decodeURIComponent(pathname); } catch { path = pathname; }
    const asset = assets.get(path) ?? index;
    if (request.headers["if-none-match"] === asset.headers.ETag) {
      const { "Content-Length": _length, ...headers } = asset.headers;
      response.writeHead(304, headers).end();
      return;
    }
    response.writeHead(200, asset.headers).end(request.method === "HEAD" ? undefined : asset.body);
  };
}
