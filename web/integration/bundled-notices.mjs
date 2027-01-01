import { readdirSync, readFileSync } from 'node:fs';
import { join, sep } from 'node:path';

const marker = `${sep}node_modules${sep}`;
const licenseFile = /^(?:licen[cs]e|copying|notice)(?:[.-].*)?$/i;

function packageRoot(id) {
  if (id.startsWith('\0')) return undefined;
  const path = id.split('?')[0];
  const index = path.lastIndexOf(marker);
  if (index === -1) return undefined;
  const rest = path.slice(index + marker.length).split(sep);
  const depth = rest[0].startsWith('@') ? 2 : 1;
  return path.slice(0, index + marker.length) + rest.slice(0, depth).join(sep);
}

export function bundledNotices() {
  const roots = new Set();
  const collect = {
    name: 'acorn-bundled-notices-collect',
    generateBundle() { for (const id of this.getModuleIds()) { const root = packageRoot(id); if (root) roots.add(root); } },
  };
  const emit = {
    name: 'acorn-bundled-notices',
    enforce: 'post',
    generateBundle() {
      for (const id of this.getModuleIds()) { const root = packageRoot(id); if (root) roots.add(root); }
      const entries = new Map();
      for (const root of roots) {
        const pkg = JSON.parse(readFileSync(join(root, 'package.json'), 'utf8'));
        const files = readdirSync(root).filter(name => licenseFile.test(name)).sort();
        if (!files.length) throw new Error(`Bundled package ${pkg.name}@${pkg.version} ships no license text; review it before bundling`);
        const license = typeof pkg.license === 'string' ? pkg.license : pkg.license?.type ?? 'see license text';
        const texts = files.map(name => `--- ${name} ---\n${readFileSync(join(root, name), 'utf8').trim()}`);
        entries.set(`${pkg.name}@${pkg.version}`, `${pkg.name}@${pkg.version} (${license})\n\n${texts.join('\n\n')}\n`);
      }
      const body = [...entries.keys()].sort().map(key => entries.get(key)).join('\n\n');
      this.emitFile({
        type: 'asset', fileName: 'THIRD_PARTY_NOTICES.txt',
        source: `This package bundles the following third-party software. Each keeps its own license.\n\n${body}`,
      });
    },
  };
  return { collect, emit };
}
