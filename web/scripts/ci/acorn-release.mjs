import { existsSync, readdirSync, readFileSync } from 'node:fs';
import { basename, dirname, join, relative, resolve, sep } from 'node:path';
import { fileURLToPath } from 'node:url';

const prefix = '@es-agentflow/acorn-ui-';
export const acornRegistry = 'https://registry.npmjs.org';
const registrySetting = /^\s*(?:(@[^:\s=]+):)?registry\s*=\s*(.*?)\s*$/i;

export function acornTarball(name, version) {
  return `${acornRegistry}/${name}/-/${name.slice(name.indexOf('/') + 1)}-${version}.tgz`;
}

export function rejectAcornRegistryOverride(npmrc, source) {
  for (const line of npmrc.split(/\r?\n/)) {
    const [, scope, value] = line.match(registrySetting) ?? [];
    if (value === undefined || (scope && scope !== prefix.split('/')[0])) continue;
    if (value.replace(/\/+$/, '') !== acornRegistry) {
      throw Error(`${source} points ${scope ?? 'the default registry'} at ${value}. Acorn installs only from ${acornRegistry}.`);
    }
  }
}
export const changeAcornAtSource = 'Make the change in Acorn UI (esconsulting-io/agentflow-ui-neutral), publish a version and pin that version here. See "Acorn release and adoption" in README.md.';
const hookFiles = ['.pnpmfile.cjs', '.pnpmfile.mjs', 'pnpmfile.js'];
const hookSettings = ['pnpmfile', 'globalPnpmfile', 'configDependencies'];
const acornPatchName = /acorn-ui|acorn[-_](?:agentflow|core|elements|lint|react|tokens|vue)/i;
const acornPatchPath = /^(?:diff --git|---|\+\+\+) .*acorn-ui-/m;
const skippedDirectories = new Set(['node_modules', '.git', 'dist', 'test-results', 'playwright-report']);
const sections = ['dependencies', 'devDependencies', 'optionalDependencies', 'peerDependencies'];
const exactVersion = /^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-((?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*)(?:\.(?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*))*))?(?:\+[0-9a-zA-Z-]+(?:\.[0-9a-zA-Z-]+)*)?$/;

function overridesMatch(overrides, version) {
  for (const [selector, pin] of Object.entries(overrides ?? {})) {
    if (selector.split('>').at(-1).trim().startsWith(prefix) && pin !== version) {
      throw Error(`Acorn override ${selector} must use the coordinated registry version ${version}.`);
    }
  }
}

export function rejectAcornPatches(settings, source) {
  for (const selector of Object.keys(settings?.patchedDependencies ?? {})) {
    if (selector.startsWith(prefix)) throw Error(`${source} patches ${selector}. ${changeAcornAtSource}`);
  }
  for (const setting of hookSettings) {
    const value = settings?.[setting];
    if (value && (typeof value !== 'object' || Object.keys(value).length)) {
      throw Error(`${source} sets ${setting}, which can load pnpm hooks that rewrite packages during installation. ${changeAcornAtSource}`);
    }
  }
}

function rejectAcornLockPatches(lock) {
  rejectAcornPatches({ patchedDependencies: lock?.patchedDependencies }, 'pnpm-lock.yaml');
  if (lock?.pnpmfileChecksum) throw Error(`pnpm-lock.yaml was resolved with a pnpm hook file. ${changeAcornAtSource}`);
  for (const key of Object.keys(lock?.snapshots ?? {})) {
    if (key.startsWith(prefix) && /^[^(]+\(patch_hash=/.test(key)) throw Error(`pnpm-lock.yaml patches ${key}. ${changeAcornAtSource}`);
  }
}

function patchFiles(directory) {
  return readdirSync(directory, { withFileTypes: true }).flatMap(entry => {
    const path = join(directory, entry.name);
    if (entry.isDirectory()) return skippedDirectories.has(entry.name) ? [] : patchFiles(path);
    return /\.(?:patch|diff)$/i.test(entry.name) ? [path] : [];
  });
}

export function rejectAcornRewrites(root, workspaceRoot = root) {
  const directories = [resolve(root)];
  while (directories.at(-1) !== resolve(workspaceRoot)) directories.push(dirname(directories.at(-1)));
  for (const directory of directories) {
    for (const name of hookFiles) {
      if (existsSync(join(directory, name))) throw Error(`${join(directory, name)} can rewrite packages during installation. ${changeAcornAtSource}`);
    }
    const npmrc = join(directory, '.npmrc');
    if (existsSync(npmrc)) {
      const settings = readFileSync(npmrc, 'utf8');
      if (/^\s*(?:global-?)?pnpmfile(?:\[\])?\s*=/im.test(settings)) throw Error(`${npmrc} loads a pnpm hook file. ${changeAcornAtSource}`);
      rejectAcornRegistryOverride(settings, npmrc);
    }
    const manifest = join(directory, 'package.json');
    if (existsSync(manifest)) rejectAcornPatches(JSON.parse(readFileSync(manifest, 'utf8')).pnpm, manifest);
  }
  const shared = join(workspaceRoot, 'patches');
  const files = new Set([...patchFiles(resolve(root)), ...(existsSync(shared) ? patchFiles(resolve(shared)) : [])]);
  for (const file of files) {
    if (acornPatchName.test(basename(file)) || acornPatchPath.test(readFileSync(file, 'utf8'))) {
      throw Error(`${file} is a patch for Acorn UI. ${changeAcornAtSource}`);
    }
  }
}

export function validateAcornManifest(manifest) {
  const pins = new Map();
  for (const section of sections) for (const [name, version] of Object.entries(manifest[section] ?? {})) {
    if (!name.startsWith(prefix)) continue;
    if (typeof version !== 'string' || !exactVersion.test(version)) {
      throw Error(`${name} must use an exact published registry version. Source archives, links, git references, tags and ranges are not release dependencies.`);
    }
    if (pins.has(name) && pins.get(name) !== version) throw Error(`Conflicting Acorn pin: ${name}.`);
    pins.set(name, version);
  }
  const versions = new Set(pins.values());
  if (!pins.size || versions.size !== 1) throw Error('All consumed Acorn packages must use one coordinated published version.');
  overridesMatch(manifest.pnpm?.overrides, [...versions][0]);
  return pins;
}

export function validateAcornLock(manifest, workspace, lock, runtime, lint, importerName = '.') {
  const pins = validateAcornManifest(manifest), version = [...pins.values()][0];
  rejectAcornPatches(manifest.pnpm, 'package.json');
  rejectAcornPatches(workspace, 'pnpm-workspace.yaml');
  rejectAcornLockPatches(lock);
  overridesMatch(workspace?.overrides, version);
  overridesMatch(lock?.overrides, version);
  for (const record of [runtime, lint]) {
    if (record?.kind !== 'published-registry-package' || record.registry !== acornRegistry ||
        !/^[a-f0-9]{40}$/.test(record.acornRevision ?? '') ||
        !/^https:\/\/github\.com\/esconsulting-io\/agentflow-ui-neutral\/actions\/runs\/\d+(?:\/attempts\/\d+)?$/.test(record.releaseWorkflow ?? '')) {
      throw Error('Acorn release records must identify a published registry release, immutable source and publication run.');
    }
  }
  if (runtime.acornRevision !== lint.acornRevision || runtime.releaseWorkflow !== lint.releaseWorkflow) {
    throw Error('Coordinated Acorn release records must identify the same source and publication run.');
  }
  const records = new Map((runtime.packages ?? []).map(item => [item.name, item]));
  if (records.has(lint.name) && (records.get(lint.name).version !== lint.version || records.get(lint.name).integrity !== lint.integrity)) {
    throw Error('Acorn runtime and lint release records disagree.');
  }
  records.set(lint.name, lint);
  const importer = lock?.importers?.[importerName];
  for (const [name, pin] of pins) {
    const record = records.get(name);
    if (record?.version !== pin || !/^sha512-[A-Za-z0-9+/]+={0,2}$/.test(record.integrity ?? '') || record.archive) {
      throw Error(`Missing matching published Acorn release record: ${name}.`);
    }
    for (const section of sections) {
      if (!Object.hasOwn(manifest[section] ?? {}, name) || section === 'peerDependencies') continue;
      const entry = importer?.[section]?.[name];
      if (entry?.specifier !== pin || entry.version?.split('(')[0] !== pin) throw Error(`Acorn lockfile importer does not match ${name}@${pin}.`);
    }
    const entry = lock?.packages?.[`${name}@${pin}`];
    if (!entry || entry.resolution?.integrity !== record.integrity) throw Error(`Acorn lockfile integrity does not match ${name}@${pin}.`);
  }
  for (const [key, entry] of Object.entries(lock?.packages ?? {})) {
    if (key.startsWith('@useagentflow/sdk@')) throw Error('The private AgentFlow SDK is present in the lockfile. Use @es-agentflow/sdk.');
    if (!key.startsWith(prefix)) continue;
    const separator = key.lastIndexOf('@'), name = key.slice(0, separator), pin = key.slice(separator + 1);
    const tarball = entry.resolution?.tarball;
    if (pin !== version || entry.resolution?.type || (tarball !== undefined && tarball !== acornTarball(name, pin))) {
      throw Error(`Acorn lockfile resolution must use the coordinated npmjs release: ${key}.`);
    }
  }
  return { version, packages: pins.size };
}

export function findLockfileRoot(root) {
  let directory = resolve(root);
  while (!existsSync(resolve(directory, 'pnpm-lock.yaml'))) {
    const parent = dirname(directory);
    if (parent === directory) return null;
    directory = parent;
  }
  return directory;
}

export async function checkAcornRelease(root = process.cwd(), { lockfile = false } = {}) {
  const read = path => readFileSync(resolve(root, path), 'utf8');
  const manifest = JSON.parse(read('package.json'));
  const pins = validateAcornManifest(manifest);
  const workspaceRoot = findLockfileRoot(root);
  rejectAcornRewrites(resolve(root), workspaceRoot ?? resolve(root));
  if (!lockfile) return { version: [...pins.values()][0], packages: pins.size };
  if (!workspaceRoot) throw Error('Cannot find the pnpm lockfile for Acorn release validation.');
  const { load } = await import('js-yaml');
  const workspaceRead = path => readFileSync(resolve(workspaceRoot, path), 'utf8');
  overridesMatch(JSON.parse(workspaceRead('package.json')).pnpm?.overrides, [...pins.values()][0]);
  const importer = relative(workspaceRoot, resolve(root)).split(sep).join('/') || '.';
  const workspace = existsSync(resolve(workspaceRoot, 'pnpm-workspace.yaml')) ? load(workspaceRead('pnpm-workspace.yaml')) : null;
  return validateAcornLock(manifest, workspace, load(workspaceRead('pnpm-lock.yaml')),
    JSON.parse(read('docs/workflows/chat-ui-package-candidate.json')), JSON.parse(read('docs/workflows/acorn-lint-candidate.json')), importer);
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  console.log(`CI_ACORN_REGISTRY_RELEASE ${JSON.stringify(await checkAcornRelease(process.cwd(), { lockfile: process.argv.includes('--lockfile') }))}`);
}
