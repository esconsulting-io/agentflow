import { createServer, type Server } from "node:http";
import { mkdtemp, readFile, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { extname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { build } from "vite";
import { expect } from "@playwright/test";
import { test } from "../e2e/safety.ts";
import { openCallbackEntry } from "../e2e/callback-entry.ts";
import { localAuthApproval } from "./auth0-fixture.ts";

let directory: string;
let server: Server;
let origin: string;
let leaks = 0;
const assetTypes = new Set<string>();
const canary = "synthetic-referrer-canary";

test.beforeAll(async () => {
  directory = await mkdtemp(join(tmpdir(), "agentflow-auth-security-"));
  await build({
    configFile: fileURLToPath(new URL("./vite.config.ts", import.meta.url)),
    build: { outDir: directory, emptyOutDir: true }, logLevel: "silent",
  });
  server = createServer(async (request, response) => {
    const path = new URL(request.url!, "http://localhost").pathname;
    if (path.startsWith("/assets/")) {
      assetTypes.add(extname(path));
      if (request.headers.referer?.includes(canary)) leaks += 1;
    }
    if (path === "/api/runtime-config") {
      response.writeHead(503); response.end("unavailable"); return;
    }
    try {
      const file = path.startsWith("/assets/") ? resolve(directory, `.${path}`) : join(directory, "index.html");
      if (!file.startsWith(`${directory}/`)) throw new Error("Invalid asset path");
      const content = await readFile(file);
      const type = { ".js": "application/javascript", ".css": "text/css", ".svg": "image/svg+xml", ".html": "text/html" }[extname(file)];
      response.writeHead(200, { "content-type": type ?? "application/octet-stream" });
      response.end(content);
    } catch { response.writeHead(404); response.end("not found"); }
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const address = server.address();
  if (!address || typeof address === "string") throw new Error("Local server unavailable");
  origin = `http://127.0.0.1:${address.port}`;
});

test.afterAll(async () => {
  if (server) await new Promise<void>((resolve) => server.close(() => resolve()));
  if (directory) await rm(directory, { recursive: true, force: true });
});

test("production callback HTML suppresses code/state referrers before assets load", async ({ page }) => {
  await page.goto(`${origin}/auth/callback?code=${canary}&state=${canary}`);
  await expect(page.getByRole("alert")).toHaveText("We couldn’t load sign-in. Please try again.");
  expect(page.url() === `${origin}/`).toBe(true);
  expect(assetTypes.has(".js") && assetTypes.has(".css")).toBe(true);
  expect(leaks).toBe(0);
});

test("local regression detects protected requests before runtime configuration resolves", async ({ context }) => {
  let requested!: () => void;
  const earlyRequest = new Promise<void>((resolve) => { requested = resolve; });
  await context.route("**/api/agentflow/**", async (route) => {
    requested();
    await route.fulfill({ json: { localAdversarialFixture: true } });
  });
  await context.route("**/api/runtime-config", async (route) => {
    await earlyRequest;
    await route.continue();
  });
  await context.addInitScript(() => {
    void fetch("/api/agentflow/api/v1/agents").catch(() => {});
  });
  const entry = await openCallbackEntry(context, localAuthApproval, "/");
  expect(entry.requestedProtectedAPI()).toBe(true);
  expect(entry.acceptedTokenResponse()).toBe(false);
});
