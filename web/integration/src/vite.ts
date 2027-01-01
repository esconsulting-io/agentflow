import { createReadStream, globSync, readFileSync } from 'node:fs';
import { dirname, join, relative, sep } from 'node:path';
import { fileURLToPath } from 'node:url';
import type { Plugin } from 'vite';

export function agentFlowConversationAssets(): Plugin {
  const pdf = dirname(fileURLToPath(import.meta.resolve('@es-agentflow/acorn-ui-elements/pdf-assets/manifest.json')));
  const elementsAssets = dirname(fileURLToPath(import.meta.resolve('@es-agentflow/acorn-ui-elements/styles.css')));
  const devAssetsPath = '/acorn-elements/';
  const devAssets = new Map(['styles.css', 'tabler-icons.svg', 'source-icons.svg', 'model-provider-icons.svg']
    .map(file => [devAssetsPath + file, join(elementsAssets, file)]));
  let geography: string | undefined;
  try {
    geography = join(dirname(fileURLToPath(import.meta.resolve('@es-agentflow/acorn-ui-map-geography/manifest.json'))), 'assets');
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== 'ERR_MODULE_NOT_FOUND') throw error;
  }
  const routes = new Map<string, string>();
  const mounts: [string, string][] = [['/acorn-pdf/', pdf], ...(geography ? [['/map-geography/', geography] as [string, string]] : [])];
  for (const [prefix, directory] of mounts) {
    for (const file of globSync('**/*', { cwd: directory, withFileTypes: true }).filter(file => file.isFile())) {
      const path = join(file.parentPath, file.name);
      routes.set(prefix + relative(directory, path).split(sep).join('/'), path);
    }
  }
  return {
    name: 'acorn-agentflow-conversation-assets',
    applyToEnvironment: environment => environment.name === 'client',
    transformIndexHtml(_html, context) {
      return context.server ? [{ tag: 'meta', attrs: { name: 'acorn-elements-assets', content: devAssetsPath } }] : [];
    },
    configureServer(server) {
      server.middlewares.use((request, response, next) => {
        const route = request.url?.split('?')[0];
        const path = route && (devAssets.get(route) ?? routes.get(route));
        if (!path || (request.method !== 'GET' && request.method !== 'HEAD')) return next();
        response.setHeader('Content-Type', path.endsWith('.mjs') ? 'text/javascript'
          : path.endsWith('.json') ? 'application/json'
          : path.endsWith('.svg') ? 'image/svg+xml'
          : path.endsWith('.css') ? 'text/css' : 'application/octet-stream');
        if (request.method === 'HEAD') return response.end();
        const stream = createReadStream(path);
        stream.on('error', next);
        stream.pipe(response);
      });
    },
    generateBundle() {
      for (const [route, path] of routes) {
        this.emitFile({ type: 'asset', fileName: route.slice(1), source: readFileSync(path) });
      }
    },
  };
}
