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
// Hey API forwards optional values explicitly between helpers. Keep the
// generated internal types accurate under exactOptionalPropertyTypes.
async function generatedOption(file, before, after) {
  const path = join(output, file + ".gen.ts");
  const source = await readFile(path, "utf8");
  if (!source.includes(before)) throw new Error("Generated option changed: " + before);
  await writeFile(path, source.replaceAll(before, after));
}
await generatedOption("client/types", "serializedBody?: string;", "serializedBody?: string | undefined;");
await generatedOption("core/pathSerializer", "allowReserved?: boolean;", "allowReserved?: boolean | undefined;");
await generatedOption("core/utils", "?: Record<string, unknown>;", "?: Record<string, unknown> | undefined;");
await generatedOption("core/params", "in: config.in,\n          map: config.map,", "in: config.in,\n          ...(config.map !== undefined && { map: config.map }),");
await generatedOption("client/client", "body: opts.body as BodyInit | null | undefined,", "body: (opts.body as BodyInit | undefined) ?? null,");
await generatedOption("client/client", "serializedBody: getValidRequestBody(opts) as BodyInit | null | undefined,", "serializedBody: (getValidRequestBody(opts) as BodyInit | undefined) ?? null,");

const sdkPath = join(output, "sdk.gen.ts");
let sdk = 'import { delivery, type Delivery } from "../delivery";\n' + await readFile(sdkPath, "utf8");
const ssePath = join(output, "core/serverSentEvents.gen.ts");
const [options, implementation] = (await readFile(ssePath, "utf8")).split("export function createSseClient");
if (!implementation) throw new Error("SSE generator contract changed");
await writeFile(ssePath, options + 'export { createSseClient } from "../../sse";\n');
// Reject a mismatched receipt before buffering a potentially unbounded event stream.
const clientPath = join(output, "client/client.gen.ts");
const client = await readFile(clientPath, "utf8");
const success = "if (response.ok) {";
if (!client.includes(success)) throw new Error("Fetch response contract changed");
await writeFile(clientPath, client.replace(success, success + `
        if (opts.parseAs === 'json' && response.headers.get('content-type')?.split(';')[0]?.trim().toLowerCase() === 'text/event-stream') {
          await response.body?.cancel();
          throw new TypeError('Expected application/json, received text/event-stream');
        }`));
const streams = [
  'import { chatEvents } from "../sse";',
  'import { delivery, type Delivery } from "../delivery";',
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
    const signature = 'options: Options<' + type + 'Data, ThrowOnError>';
    const route = "url: '" + url + "',\n    ...options,";
    if (!sdk.includes(signature) || !sdk.includes(route)) throw new Error("Mixed operation changed: " + url);
    sdk = sdk.replace(signature, signature + " & { body: Delivery<false> }")
      .replace(route, route + "\n    body: delivery(options.body, false),\n    parseAs: 'json',");
    streams.push(`
export async function* stream${type}(options: Options<Types.${type}Data> & { body: Delivery<true> }): AsyncGenerator<Types.${event}> {
  const controller = new AbortController();
  const signal = options.signal ? AbortSignal.any([controller.signal, options.signal]) : controller.signal;
  const headers = new Headers(options.headers as HeadersInit);
  headers.set("Accept", "text/event-stream");
  ${multipart ? 'headers.delete("Content-Type");' : 'headers.set("Content-Type", "application/json");'}
  try {
    const { stream } = await (options.client ?? defaultClient).sse.${method}<{200: Types.${event}}, unknown, boolean>({
      ...options, body: delivery(options.body, true), url: ${JSON.stringify(url)}, security: ${JSON.stringify(security)},
      ${multipart ? '...formDataBodySerializer, headers: { ...Object.fromEntries(headers), "Content-Type": null },' : "headers,"} signal, sseMaxRetryAttempts: 1,
    });
    yield* ${url === "/api/v1/agents/{agent_id}/chat" ? "chatEvents(stream, signal)" : "stream"};
  } finally {
    controller.abort();
  }
}`);
  }
}
await writeFile(sdkPath, sdk);
await writeFile(join(output, "streams.gen.ts"), streams.join("\n") + "\n");
