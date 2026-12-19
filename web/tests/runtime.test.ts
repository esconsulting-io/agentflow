import assert from "node:assert/strict";
import { test } from "node:test";
import { loadRuntimeConfig } from "../src/lib/runtime.ts";
import worker from "../src/worker.ts";

test("loader accepts explicit preview configuration", async (t) => {
  const response = await worker.fetch(new Request("https://app.example.com/api/runtime-config"), { APP_PREVIEW_MODE: "true" });
  t.mock.method(globalThis, "fetch", async () => response);
  assert.equal((await loadRuntimeConfig()).mode, "preview");
});

test("loader rejects HTTP, network, JSON, and contract failures without entering preview", async (t) => {
  const fetch = t.mock.method(globalThis, "fetch");
  const preview = await (await worker.fetch(new Request("https://app.example.com/api/runtime-config"), { APP_PREVIEW_MODE: "true" })).json();
  for (const value of [
    null, {}, { app: {}, auth: {} }, { app: {}, auth: {}, mode: "live", agentflow: {} },
    { ...preview, mode: ["preview"] },
    { ...preview, auth: { ...preview.auth, required: false } },
    { ...preview, agentflow: { ...preview.agentflow, enabled: true } },
    { ...preview, agentflow: { ...preview.agentflow, scopes: [null] } },
  ]) {
    fetch.mock.mockImplementation(async () => Response.json(value));
    await assert.rejects(loadRuntimeConfig(), /configuration/i);
  }
  fetch.mock.mockImplementation(async () => new Response("broken", { status: 503 }));
  await assert.rejects(loadRuntimeConfig(), /configuration/i);
  fetch.mock.mockImplementation(async () => new Response("invalid JSON"));
  await assert.rejects(loadRuntimeConfig(), /configuration/i);
  fetch.mock.mockImplementation(async () => { throw new Error("offline"); });
  await assert.rejects(loadRuntimeConfig(), /configuration/i);
});
