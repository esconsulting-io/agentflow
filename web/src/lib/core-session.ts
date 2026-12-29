import { createClient, type AuthStrategy } from "@es-agentflow/sdk";
import { readResponseError } from "./read-response-error.ts";

export type WorkspaceAuth = AuthStrategy & { principalProvider?: string };

export interface WorkspaceSession {
  endpoint: string;
  auth: WorkspaceAuth;
  transport: { extra_headers: Record<string, string>; timeout: number };
}

export function workspaceSession(endpoint: string, auth: WorkspaceAuth, extra_headers: Record<string, string> = {}, timeout = 30): WorkspaceSession {
  return { endpoint, auth, transport: { extra_headers: { ...extra_headers }, timeout } };
}

export function coreSession(
  endpoint: string,
  headers: Headers,
  timeoutSeconds: number,
  signal: AbortSignal,
  send: (request: Request) => Promise<Response>,
) {
  const client = createClient({
    baseUrl: endpoint,
    headers,
    fetch: async (input, init) => {
      const request = new Request(input, init);
      const response = await send(request);
      if (request.method === "GET" && !response.ok) {
        throw readResponseError("The workspace request failed.", response);
      }
      return response;
    },
  });
  return ({ stream = false } = {}) => ({
    client,
    signal: stream ? signal : AbortSignal.any([signal, AbortSignal.timeout(Math.ceil(timeoutSeconds * 1000))]),
    throwOnError: true as const,
  });
}
