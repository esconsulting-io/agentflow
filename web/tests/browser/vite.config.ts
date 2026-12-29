import { fileURLToPath } from "node:url";
import { realpathSync } from "node:fs";
import vue from "@vitejs/plugin-vue";
import { defineConfig } from "vite";
import type { Plugin, PreviewServer, ViteDevServer } from 'vite';
import worker from "../../src/worker.ts";
import { localPort } from "./local-origin.ts";
import { costPreviewPlugin } from './cost-preview-plugin.ts';
import { agentFlowConversationAssets } from '@es-agentflow/acorn-ui-agentflow/vite';
const localCacheDir = `/tmp/agentflow-local-vite-${localPort}`;

// Two application modules are empty on purpose and exist to be replaced here: with them the
// foundation's scene seams can be exercised by a test-only scene. The replacements stay inert
// unless a test sets `__agentSceneProbe` before the page loads.
const probes = new Map([
  [fileURLToPath(new URL("../../src/lib/agents/scenes/test-only.ts", import.meta.url)), fileURLToPath(new URL("./probes/probe-scenes.ts", import.meta.url))],
  [fileURLToPath(new URL("../../src/components/agents/SceneProbe.vue", import.meta.url)), fileURLToPath(new URL("./probes/SceneProbe.vue", import.meta.url))],
]);

function localAuthRuntime(): Plugin {
  const configure = (server: ViteDevServer | PreviewServer) => {
    server.middlewares.use('/api/runtime-config', async (_request, response) => {
      const result = await worker.fetch(new Request('https://app.example.invalid/api/runtime-config'), {
        APP_PREVIEW_MODE: process.env.AGENTFLOW_REPLAY_PREVIEW === 'true' ? 'true' : 'false', AUTH_PROVIDER: 'auth0', AUTH0_DOMAIN: 'login.example.invalid',
        AUTH0_CLIENT_ID: 'local-shared-client', AUTH0_AUDIENCE: 'https://api.example.invalid', AUTH_CLAIM_NAMESPACE: 'https://tokens.example.invalid/',
        AGENTFLOW_API_URL: 'https://api.example.invalid', AGENTFLOW_SCOPES: 'agentflow:admin',
      });
      response.writeHead(result.status, Object.fromEntries(result.headers));
      response.end(await result.text());
    });
  };
  return { name: 'local-auth-runtime', configureServer: configure, configurePreviewServer(server) {
    configure(server);
    server.middlewares.use((request, response, next) => {
      const entry = request.url === '/src/lib/tools-focus.ts' ? 'focus'
        : request.url === '/tests/browser/probes/harness-runtime.ts' ? 'harnessRuntime' : null;
      if (entry) {
        response.writeHead(302, { location: `/assets/${entry}.js` });
        response.end();
        return;
      }
      next();
    });
  } };
}

export default defineConfig({
  root: fileURLToPath(new URL("../..", import.meta.url)),
  cacheDir: localCacheDir,
  envDir: false,
  resolve: { dedupe: ["vue"], alias: [{ find: "./lib/demo-scope-directory", replacement: fileURLToPath(new URL("../fixtures/tools-scope-directory.ts", import.meta.url)) }, { find: /^.*\/lib\/demo-model-access-repository(?:\.ts)?$/, replacement: fileURLToPath(new URL("../fixtures/model-access-remote-repository.ts", import.meta.url)) }] },
  plugins: [{
    name: "agent-scene-probes", enforce: "pre",
    async resolveId(source, importer) {
      if (!importer || !/test-only|SceneProbe/.test(source)) return null;
      const resolved = await this.resolve(source, importer, { skipSelf: true });
      return resolved && probes.get(resolved.id.split("?")[0]) || null;
    },
  }, process.env.AGENTFLOW_TEST_ELEMENTS === "source" && {
    name: "native-screen-probes",
    enforce: "pre",
    resolveId(id) {
      if (id === "vue") return fileURLToPath(new URL("../../scripts/dom-target/index.mjs", import.meta.url));
    },
  }, vue(process.env.AGENTFLOW_TEST_ELEMENTS === "source" ? { template: { compilerOptions: { hoistStatic: false } } } : {}),
  agentFlowConversationAssets(), costPreviewPlugin(), localAuthRuntime()],
  server: {
    host: "127.0.0.1", port: localPort, strictPort: true,
    // Auth0 releases its callback before this lazy workspace is requested. Transform its
    // import graph up front so the first fixture assertion measures UI readiness, not Vite's
    // cold compilation waterfall. Later tests already reuse the transformed modules.
    warmup: { clientFiles: ["./src/components/agents/LiveAgentsEntry.vue"] },
    fs: {
      allow: [fileURLToPath(new URL("../..", import.meta.url)), localCacheDir, realpathSync(new URL("../../node_modules/@es-agentflow/acorn-ui-elements", import.meta.url))],
    },
  },
});
