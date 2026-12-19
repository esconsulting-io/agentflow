import type { Plugin } from "vite";
import type { RuntimeConfig } from "../src/lib/runtime-config.ts";

export const localRuntimeConfig: RuntimeConfig = {
  app: { name: "AgentFlow", slug: "agentflow-local" }, mode: "local",
  auth: { provider: null, required: false, callbackPath: "/auth/callback", logoutPath: "/auth/logout",
    auth0: { audience: null, clientId: null, domain: null } },
  agentflow: { enabled: true, proxyPath: "/api/agentflow", scopes: [], tenantSwitching: false, tenantMode: "single" },
};

export function localCoreTarget(value = "http://127.0.0.1:8001"): string {
  const url = new URL(value);
  if (url.protocol !== "http:" || !["localhost", "127.0.0.1", "[::1]"].includes(url.hostname) ||
      url.username || url.password || url.pathname !== "/" || url.search || url.hash) {
    throw new Error("AGENTFLOW_LOCAL_API_URL must be a loopback HTTP origin, for example http://127.0.0.1:8001");
  }
  return url.origin;
}

export function localRuntime(): Plugin {
  return { name: "agentflow-local-runtime", apply: "serve", configureServer(server) {
    server.middlewares.use((request, response, next) => {
      if (request.headers.origin && request.headers.origin !== `http://${request.headers.host}`) {
        response.writeHead(403).end("Local mode accepts same-origin requests only"); return;
      }
      if (request.url?.split("?")[0] !== "/api/runtime-config") { next(); return; }
      response.writeHead(200, { "Content-Type": "application/json", "Cache-Control": "no-store" });
      response.end(JSON.stringify(localRuntimeConfig));
    });
  } };
}
