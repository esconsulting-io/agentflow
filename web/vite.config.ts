import { cloudflare } from "@cloudflare/vite-plugin";
import { realpathSync } from "node:fs";
import { fileURLToPath } from "node:url";
import vue from "@vitejs/plugin-vue";
import { defineConfig } from "vite";
import { agentFlowConversationAssets } from "@es-agentflow/acorn-ui-agentflow/vite";
import { localCoreTarget, localRuntime } from "./scripts/local-vite.ts";

export default defineConfig(({ mode, command }) => {
  const local = mode === "single-tenant";
  if (local && command !== "serve") throw new Error("Local no-auth mode is development-only; use the normal build for deployment.");
  const node = mode === "node";
  if (node && command !== "build") throw new Error("Node mode only builds; use the normal development server.");
  return {
  resolve: { dedupe: ["vue"] },
  plugins: [vue(), agentFlowConversationAssets(), ...(local ? [localRuntime()] : node ? [] : [cloudflare({ viteEnvironment: { name: "worker" } })])],
  server: {
    host: "127.0.0.1",
    ...(local ? { proxy: { "/api/agentflow": {
      target: localCoreTarget(process.env.AGENTFLOW_LOCAL_API_URL),
      rewrite: (path: string) => path.replace(/^\/api\/agentflow(?=\/|\?|$)/, ""),
      configure(proxy) {
        proxy.on("proxyReq", request => {
          for (const name of request.getHeaderNames()) {
            if (name === "authorization" || name.startsWith("x-agentflow-") || name === "snc-tenant" || name === "snc-userid") request.removeHeader(name);
          }
        });
      },
    } } } : {}),
    fs: {
      allow: [fileURLToPath(new URL(".", import.meta.url)), realpathSync(new URL("./node_modules/@es-agentflow/acorn-ui-elements", import.meta.url))],
    },
  },
  ...(node ? { builder: {}, environments: {
    client: { build: { outDir: "dist/node/client" } },
    ssr: {
      resolve: { noExternal: true as const },
      build: { outDir: "dist/node/server", copyPublicDir: false, rolldownOptions: { input: { node: "server/node.ts", admin: "server/admin.ts" }, output: { entryFileNames: "[name].mjs" } } },
    },
  } } : !local ? { environments: {
    worker: { build: { sourcemap: true } },
  } } : {}),
}; });
