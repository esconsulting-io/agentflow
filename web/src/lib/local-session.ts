import type { AuthStrategy } from "@es-agentflow/sdk";
import type { WorkspaceSession } from "./core-session.ts";

const localStrategies = new WeakSet<AuthStrategy>();

export function createLocalAuthStrategy(): AuthStrategy {
  const strategy: AuthStrategy = { async headers() { return {}; }, async refresh() {} };
  localStrategies.add(strategy);
  return strategy;
}

export function isLocalSession(client: Pick<WorkspaceSession, "auth" | "endpoint">): boolean {
  const url = new URL(client.endpoint);
  return localStrategies.has(client.auth) && url.protocol === "http:" &&
    ["localhost", "127.0.0.1", "[::1]"].includes(url.hostname);
}

export function hasSessionAuthorization(client: Pick<WorkspaceSession, "auth" | "endpoint">, headers: Headers): boolean {
  return /^Bearer \S+$/i.test(headers.get("authorization") ?? "") || isLocalSession(client);
}
