import { callHost } from "../sdk/host_rpc.ts";

export function installFetchShim(allowlist: string[]): void {
  const allowed = new Set(allowlist);
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const request = new Request(input, init);
    const url = new URL(request.url);
    if (!allowed.has(url.hostname)) {
      throw new Error(`fetch to ${url.hostname} is not allowlisted`);
    }
    const bytes = request.body === null ? null : new Uint8Array(await request.arrayBuffer());
    if (bytes && bytes.length > 1024 * 1024) throw new Error("Sandbox HTTP request exceeds the 1 MiB limit");
    const body = bytes ? btoa(Array.from(bytes, (byte) => String.fromCharCode(byte)).join("")) : null;
    const result = await callHost("http.request", {
      url: request.url,
      method: request.method,
      headers: Object.fromEntries(request.headers),
      body_base64: body,
    }) as { status: number; headers: Record<string, string>; body_base64: string };
    const responseBody = [101, 204, 205, 304].includes(result.status) || request.method === "HEAD"
      ? null
      : Uint8Array.from(atob(result.body_base64), (char) => char.charCodeAt(0));
    return new Response(responseBody, { status: result.status, headers: result.headers });
  }) as typeof fetch;
}
