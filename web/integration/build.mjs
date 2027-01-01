import { build } from 'vite';
import vue from '@vitejs/plugin-vue';
import { copyFile, readFile } from 'node:fs/promises';
import { fileURLToPath } from 'node:url';
import { bundledNotices } from './bundled-notices.mjs';

const catalog = new URL('./src/lib/chat-map-geography-manifest.json', import.meta.url);
let dataset;
try {
  dataset = new URL(import.meta.resolve('@es-agentflow/acorn-ui-map-geography/manifest.json'));
} catch (error) {
  if (error.code !== 'ERR_MODULE_NOT_FOUND') throw error;
}
if (dataset && !(await readFile(catalog)).equals(await readFile(dataset))) {
  throw new Error('Update the Workspace geography catalog to match the installed Acorn dataset.');
}

const notices = bundledNotices();
await build({
  root: fileURLToPath(new URL('.', import.meta.url)),
  configFile: false,
  base: './',
  plugins: [vue(), notices.emit],
  worker: { plugins: () => [notices.collect] },
  build: {
    target: 'es2022',
    lib: {
      entry: { react: 'src/react.tsx', index: 'src/index.ts', conversation: 'src/conversation.ts', vite: 'src/vite.ts' },
      formats: ['es'], fileName: (_format, entry) => entry + '.js', cssFileName: 'styles',
    },
    rolldownOptions: { external: [/^react(?:\/jsx-runtime)?$/, /^react-dom$/, /^vue$/, /^@es-agentflow\/acorn-ui-/, /^@es-agentflow\/sdk$/, /^papaparse$/, /^node:/, /^vite$/] },
  },
});
await copyFile(catalog, new URL('./dist/map-geography-manifest.json', import.meta.url));
