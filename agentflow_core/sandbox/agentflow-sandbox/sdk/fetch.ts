/**
 * `fetch` for customer toolkits. AgentFlow bundles this module first into every
 * toolkit, and SugarBun grants the worker no network: each request goes to the
 * host as `http.request`, where SandboxHostBridge applies the tool's declared
 * hosts, the public-address resolver, the eval egress guard and the 1 MiB caps.
 */
declare const sugarbun: {
  hostCall(name: string, payload: unknown): Promise<unknown>;
};

const MAX_BODY_BYTES = 1024 * 1024;
const NULL_BODY_STATUSES = [101, 204, 205, 304];

function toBase64(bytes: Uint8Array): string {
  let binary = "";
  for (let index = 0; index < bytes.length; index += 0x8000) {
    binary += String.fromCharCode(...bytes.subarray(index, index + 0x8000));
  }
  return btoa(binary);
}

globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
  const request = new Request(input, init);
  const bytes = request.body === null ? null : new Uint8Array(await request.arrayBuffer());
  if (bytes && bytes.length > MAX_BODY_BYTES) throw new Error("Sandbox HTTP request exceeds the 1 MiB limit");
  const result = await sugarbun.hostCall("http.request", {
    url: request.url,
    method: request.method,
    headers: Object.fromEntries(request.headers),
    body_base64: bytes ? toBase64(bytes) : null,
  }) as { status: number; headers: Record<string, string>; body_base64: string };
  const body = NULL_BODY_STATUSES.includes(result.status) || request.method === "HEAD"
    ? null
    : Uint8Array.from(atob(result.body_base64), (char) => char.charCodeAt(0));
  return new Response(body, { status: result.status, headers: result.headers });
}) as typeof fetch;
