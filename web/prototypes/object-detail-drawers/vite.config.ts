import { fileURLToPath } from 'node:url';
import vue from '@vitejs/plugin-vue';
import { defineConfig } from 'vite';

const localPath = (relative: string) => fileURLToPath(new URL(relative, import.meta.url));

export default defineConfig({
  root: localPath('.'),
  base: '/prototypes/object-detail-drawers/',
  publicDir: localPath('../../public'),
  cacheDir: localPath('../../node_modules/.vite/object-detail-drawers'),
  envDir: false,
  plugins: [vue()],
  resolve: { dedupe: ['vue'] },
  server: { host: '127.0.0.1', port: 5372, strictPort: true, fs: { allow: [localPath('../..')] } },
});
