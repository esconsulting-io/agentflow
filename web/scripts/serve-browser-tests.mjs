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

await build({
  configFile,
  mode: 'development',
  build: {
    outDir,
    emptyOutDir: true,
    minify: 'oxc',
    cssMinify: false,
    rolldownOptions: {
      input: {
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
