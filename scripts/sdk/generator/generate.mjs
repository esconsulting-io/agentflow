import { createHash } from "node:crypto";
import { join } from "node:path";
import { readFile, writeFile } from "node:fs/promises";
import { createClient } from "@hey-api/openapi-ts";

const [schema, output] = process.argv.slice(2);
const source = await readFile(schema);
const spec = JSON.parse(source);
// Hey API parses SSE data before yielding it. Type that value from the decoded
// event declaration while retaining the string wire schema in the snapshot.
for (const item of Object.values(spec.paths)) {
  for (const operation of Object.values(item)) {
    const sse = operation.responses?.["200"]?.content?.["text/event-stream"];
    if (sse?.["x-sse-data-schema"]) sse.schema = sse["x-sse-data-schema"];
  }
}
await createClient({
  input: spec,
  output,
  plugins: [
    "@hey-api/typescript",
    { name: "@hey-api/client-fetch", baseUrl: false },
    "@hey-api/sdk",
  ],
});
await writeFile(
  join(output, "openapi.sha256"),
  createHash("sha256").update(source).digest("hex") + "\n"
);

// Hey API selects JSON for mixed JSON/SSE responses. Expose the second representation
// with the same generated input type and the event schema declared by Core.
const streams = [
  "// Generated from responses declaring both JSON and text/event-stream.",
  'import { client as defaultClient } from "./client.gen";',
  'import { formDataBodySerializer } from "./client";',
  'import type { Options } from "./sdk.gen";',
  'import type * as Types from "./types.gen";',
];
for (const [url, item] of Object.entries(spec.paths)) {
  for (const [method, operation] of Object.entries(item)) {
    const media = operation.responses?.["200"]?.content;
    const sse = media?.["text/event-stream"];
    if (!sse || !media["application/json"]) continue;
    const words = operation.operationId.split("_").filter(Boolean);
    const type = words.map((w) => w[0].toUpperCase() + w.slice(1)).join("");
    const ref = sse["x-sse-data-schema"]?.$ref;
    if (!ref?.startsWith("#/components/schemas/"))
      throw new Error("Missing SSE event model for " + url);
    const multipart = Boolean(operation.requestBody?.content?.["multipart/form-data"]);
    const event = ref.split("/").pop();
    const security = (operation.security ?? spec.security ?? []).flatMap(requirement =>
      Object.keys(requirement).map(key => spec.components.securitySchemes[key])
    );
    streams.push(`
export async function* stream${type}(options: Options<Types.${type}Data>): AsyncGenerator<Types.${event}> {
  const controller = new AbortController();
  const signal = options.signal ? AbortSignal.any([controller.signal, options.signal]) : controller.signal;
  const headers = new Headers(options.headers as HeadersInit);
  headers.set("Accept", "text/event-stream");
  ${multipart ? 'headers.delete("Content-Type");' : 'headers.set("Content-Type", "application/json");'}
  try {
    const { stream } = await (options.client ?? defaultClient).sse.${method}<{200: Types.${event}}, unknown, boolean>({
      ...options, url: ${JSON.stringify(url)}, security: ${JSON.stringify(security)},
      ${multipart ? '...formDataBodySerializer, headers: { ...Object.fromEntries(headers), "Content-Type": null },' : "headers,"} signal, sseMaxRetryAttempts: 1,
      onSseError(error) { if (!signal.aborted) throw error; },
    });
    yield* stream;
  } finally {
    controller.abort();
  }
}`);
  }
}
await writeFile(join(output, "streams.gen.ts"), streams.join("\n") + "\n");
