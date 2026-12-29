import { fileURLToPath } from 'node:url';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { globSync } from 'node:fs';
import { localPort } from '../tests/browser/local-origin.ts';

process.env.NODE_ENV = 'development';
const { build, preview } = await import('vite');
const root = fileURLToPath(new URL('..', import.meta.url));
const configFile = join(root, 'tests/browser/vite.config.ts');
const outDir = join(tmpdir(), `agentflow-browser-build-${localPort}`);
const host = process.env.AGENTFLOW_TEST_ELEMENTS;
if (host && !["1", "react", "vue", "source"].includes(host)) {
  throw new Error("AGENTFLOW_TEST_ELEMENTS must be 1, react, vue or source.");
}

await build({
  configFile,
  plugins: host && host !== "source" ? [{
    name: "packaged-workspace",
    enforce: "pre",
    load(id) {
      if (id !== join(root, "src/main.ts")) return;
      const styles = `
        import "../dist/elements/styles.css";
        import "./standalone.css";
      `;
      if (host === "react") return styles + `
        import { createElement } from "react";
        import { createRoot } from "react-dom/client";
        import { AgentFlowWorkspace, createWorkspaceRuntime } from "../dist/elements/react.js";
        const runtime = createWorkspaceRuntime();
        createRoot(document.getElementById("app")).render(createElement(AgentFlowWorkspace, { runtime }));
      `;
      if (host === "vue") return styles + `
        import { createApp, h } from "vue";
        import { AgentFlowWorkspace, createWorkspaceRuntime } from "../dist/elements/vue.js";
        const runtime = createWorkspaceRuntime();
        createApp(() => h(AgentFlowWorkspace, { runtime })).mount("#app");
      `;
      return styles + `
        import { registerWorkspace, createWorkspaceRuntime } from "../dist/elements/vanilla.js";
        registerWorkspace();
        const workspace = document.createElement("agentflow-workspace");
        workspace.runtime = createWorkspaceRuntime();
        document.getElementById("app").append(workspace);
      `;
    },
  }] : [],
  mode: 'development',
  build: {
    outDir,
    emptyOutDir: true,
    minify: 'oxc',
    cssMinify: false,
    rolldownOptions: {
      input: host === "source" ? { index: join(root, "index.html") } : {
        index: join(root, 'index.html'),
        focus: join(root, 'src/lib/tools-focus.ts'),
        harnessRuntime: join(root, 'tests/browser/probes/harness-runtime.ts'),
        ...Object.fromEntries(globSync('tests/browser/**/*.html', { cwd: root }).map(path => [path, join(root, path)])),
      },
      preserveEntrySignatures: 'strict',
      output: { entryFileNames: 'assets/[name].js', keepNames: true },
    },
  },
});
const server = await preview({
  configFile,
  mode: 'development',
  build: { outDir },
  preview: { host: '127.0.0.1', port: localPort, strictPort: true },
});
const longerThanAnySuiteRunMs = 60 * 60_000;
server.httpServer.keepAliveTimeout = longerThanAnySuiteRunMs;
server.printUrls();
for (const signal of ['SIGINT', 'SIGTERM']) {
  process.once(signal, () => {
    server.httpServer.close(() => process.exit(0));
    server.httpServer.closeAllConnections();
  });
}
