import { execFileSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { existsSync, lstatSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, realpathSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, relative, resolve, sep } from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
import { fileURLToPath } from 'node:url';
import { changeAcornAtSource, findLockfileRoot } from './acorn-release.mjs';

const scope = '@esconsulting-io', prefix = `${scope}/acorn-ui-`;

function contents(directory) {
  const files = new Map();
  const visit = current => {
    for (const entry of readdirSync(current, { withFileTypes: true })) {
      const path = join(current, entry.name), name = relative(directory, path).split(sep).join('/');
      if (name === 'node_modules/.bin') continue;
      if (entry.isDirectory()) visit(path);
      else files.set(name, entry.isFile() ? createHash('sha256').update(readFileSync(path)).digest('hex') : 'not a regular file');
    }
  };
  visit(directory);
  return files;
}

export function installedAcornPackages(root, workspaceRoot = root) {
  const found = new Map();
  const collect = modules => {
    const scoped = join(modules, scope);
    if (!existsSync(scoped)) return;
    for (const name of readdirSync(scoped)) {
      const path = join(scoped, name);
      if (name.startsWith('acorn-ui-') && (existsSync(path) || lstatSync(path).isSymbolicLink())) found.set(realpathSync(path), `${scope}/${name}`);
    }
  };
  for (const directory of new Set([resolve(root), resolve(workspaceRoot)])) {
    const modules = join(directory, 'node_modules'), store = join(modules, '.pnpm');
    collect(modules);
    if (existsSync(store)) for (const entry of readdirSync(store)) collect(entry === 'node_modules' ? join(store, entry) : join(store, entry, 'node_modules'));
  }
  return found;
}

async function download(url) {
  const token = process.env.GH_PACKAGES_TOKEN;
  if (!token) throw Error('Set GH_PACKAGES_TOKEN to compare the installed Acorn packages with the registry.');
  for (let attempt = 1; ; attempt += 1) {
    try {
      const response = await fetch(url, { headers: { authorization: `Bearer ${token}` }, signal: AbortSignal.timeout(60_000) });
      if (!response.ok) throw Error(`The Acorn registry returned ${response.status} for ${url}.`);
      return Buffer.from(await response.arrayBuffer());
    } catch (error) {
      if (attempt === 4) throw error;
      await delay(attempt * 1000);
    }
  }
}

export async function checkInstalledAcorn(root = process.cwd(), { fetchTarball = download } = {}) {
  const workspaceRoot = findLockfileRoot(root);
  if (!workspaceRoot) throw Error('Cannot find the pnpm lockfile for the installed Acorn check.');
  const { load } = await import('js-yaml');
  const locked = load(readFileSync(join(workspaceRoot, 'pnpm-lock.yaml'), 'utf8')).packages ?? {};
  const manifest = JSON.parse(readFileSync(join(root, 'package.json'), 'utf8'));
  for (const name of Object.keys({ ...manifest.dependencies, ...manifest.devDependencies })) {
    if (name.startsWith(prefix) && !existsSync(join(root, 'node_modules', name))) throw Error(`${name} is not installed.`);
  }
  const installed = installedAcornPackages(root, workspaceRoot), published = new Map();
  const scratch = mkdtempSync(join(tmpdir(), 'acorn-published-'));
  try {
    for (const [directory, name] of installed) {
      const key = `${name}@${JSON.parse(readFileSync(join(directory, 'package.json'), 'utf8')).version}`;
      const resolution = locked[key]?.resolution;
      if (!resolution) throw Error(`The installed ${key} at ${directory} is not in the lockfile. ${changeAcornAtSource}`);
      if (!published.has(key)) {
        const tarball = await fetchTarball(resolution.tarball);
        if (`sha512-${createHash('sha512').update(tarball).digest('base64')}` !== resolution.integrity) throw Error(`The registry archive for ${key} does not match the lockfile integrity.`);
        const target = join(scratch, String(published.size));
        mkdirSync(target);
        writeFileSync(`${target}.tgz`, tarball);
        execFileSync('tar', ['-xzf', `${target}.tgz`, '-C', target, '--strip-components=1']);
        published.set(key, contents(target));
      }
      const expected = published.get(key), actual = contents(directory);
      const changed = [...new Set([...expected.keys(), ...actual.keys()])].filter(file => expected.get(file) !== actual.get(file));
      if (changed.length) {
        throw Error(`The installed ${key} differs from the published package in ${changed.length} file(s): ${changed.slice(0, 5).join(', ')}. ${changeAcornAtSource}`);
      }
    }
  } finally { rmSync(scratch, { recursive: true, force: true }); }
  return { directories: installed.size, packages: [...published.keys()].sort() };
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  console.log(`CI_ACORN_INSTALLED ${JSON.stringify(await checkInstalledAcorn())}`);
}
