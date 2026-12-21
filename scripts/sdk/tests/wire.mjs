import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import * as sdk from "@es-agentflow/sdk";

const fixture = JSON.parse(readFileSync(new URL("./wire.json", import.meta.url)));
const spec = JSON.parse(readFileSync(process.env.SDK_TEST_SPEC));
for (const [url, item] of Object.entries(spec.paths)) {
  for (const [method, operation] of Object.entries(item)) {
    if (!operation.operationId) continue;
    const words = operation.operationId.split("_").filter(Boolean);
    const name = words.map((w) => w[0].toUpperCase() + w.slice(1)).join("");
    const call = sdk[name[0].toLowerCase() + name.slice(1)];
    assert.equal(typeof call, "function", operation.operationId);
    const path = Object.fromEntries(
      [...url.matchAll(/\{([^}]+)\}/g)].map(([, key]) => [key, "value"])
    );
    for (const [code, response] of Object.entries(operation.responses)) {
      if (!code.startsWith("2")) continue;
      const mediaTypes = Object.keys(response.content ?? {});
      for (const media of mediaTypes.length ? mediaTypes : [""]) {
        const isStream = media === "text/event-stream";
        const events =
          url === "/api/v1/agents/{agent_id}/chat"
            ? [fixture.runEvent, { type: "end", call_id: "run-1" }]
            : [fixture.runEvent];
        const fetch = async (request) => {
          assert.equal(request.method, method.toUpperCase());
          assert.equal(new URL(request.url).pathname, url.replace(/\{[^}]+\}/g, "value"));
          if (options.body) {
            const body = request.headers.get("content-type")?.startsWith("multipart/form-data")
              ? Object.fromEntries(await request.formData())
              : await request.json();
            if ("delivery" in options.body)
              assert.equal(body.delivery.mode, isStream ? "stream" : "complete", name);
            else assert.equal(String(body.stream), String(isStream), name);
          }
          const payload = isStream
            ? events.map((event) => `data: ${JSON.stringify(event)}\n\n`).join("")
            : '{"id":"fixture"}';
          return new Response(media ? payload : null, {
            status: Number(code),
            headers: {
              "Content-Type": media === "*/*" ? "application/octet-stream" : media,
            },
          });
        };
        const options = {
          client: sdk.createClient({
            baseUrl: "http://fixture.invalid",
            fetch,
          }),
          path,
          headers: { Accept: media },
          throwOnError: true,
          sseMaxRetryAttempts: 1,
          onSseError(error) {
            throw error;
          },
        };
        if (
          operation.responses[200]?.content?.["text/event-stream"] &&
          operation.responses[200]?.content?.["application/json"]
        ) {
          options.body =
            url.includes("/turns") && !url.endsWith("/retry")
              ? { delivery: { mode: isStream ? "stream" : "complete" } }
              : {};
        }
        if (isStream) {
          const stream = response.content["application/json"]
            ? sdk["stream" + name](options)
            : (await call(options)).stream;
          assert.deepEqual(await Array.fromAsync(stream), events, name);
        } else {
          const result = await call(options);
          assert.equal(result.response.status, Number(code), name);
          if (media === "application/json") assert.equal(result.data.id, "fixture", name);
          else if (media) {
            const text = typeof result.data === "string" ? result.data : await result.data.text();
            assert.equal(text, '{"id":"fixture"}', name);
          }
        }
      }
    }
  }
}

const client = sdk.createClient({ baseUrl: process.env.SDK_TEST_ENDPOINT });
const body = { files: [new File([fixture.text], fixture.filename)] };
const preview = sdk.previewKnowledgeBaseApiV1KnowledgeBasesPreviewPost;
const { data } = await preview({ client, body, throwOnError: true });
assert.equal(data.preview.files[0].original_name, fixture.filename);
const events = await Array.fromAsync(
  sdk.streamPreviewKnowledgeBaseApiV1KnowledgeBasesPreviewPost({
    client,
    body: { ...body, stream: true },
  })
);
assert.deepEqual(
  events.map((event) => event.type),
  fixture.events
);
assert.equal(events[1].original_name, fixture.filename);
assert.equal(events.at(-1).metrics.total_files_sampled, 1);
const invalid = await preview({ client, body: { files: [] } });
assert.equal(invalid.response.status, fixture.invalidStatus);
assert.ok(invalid.error);
