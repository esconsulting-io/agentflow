import test, { type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { cpSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { load } from 'js-yaml';
import { checkAcornRelease } from '../scripts/ci/acorn-release.mjs';
import { checkInstalledAcorn } from '../scripts/ci/acorn-installed.mjs';

const version = '1.2.3', registry = 'https://registry.npmjs.org';
const names = ['core', 'tokens', 'elements', 'vue', 'react', 'lint', 'map-geography'].map(name => `@es-agentflow/acorn-ui-${name}`);
const core = names[0], elements = names[2];
const source = /Make the change in Acorn UI \(esconsulting-io\/agentflow-ui-neutral\)/;
type Json = Record<string, unknown>;
type Consumer = { root: string; app: string; manifest: Json & { pnpm: Json }; workspace: Json; lock: Json & { snapshots: Json };
  tarballs: Map<string, Buffer>; installedFile: (name: string, file?: string) => string; save: () => void };

function write(path: string, content: string) {
  mkdirSync(dirname(path), { recursive: true });
  writeFileSync(path, content);
}

function consumer(t: TestContext, importer: string): Consumer {
  const root = realpathSync(mkdtempSync(join(tmpdir(), 'acorn-patch-')));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const app = join(root, importer), tarballs = new Map<string, Buffer>();
  const store = (name: string) => join(root, 'node_modules/.pnpm', `${name.replace('/', '+')}@${version}`, 'node_modules', name);
  const records = names.map(name => {
    const directory = store(name);
    write(join(directory, 'package.json'), JSON.stringify({ name, version }));
    write(join(directory, 'dist/index.js'), `export const name = '${name}';\n`);
    const archive = join(root, 'archives', name);
    cpSync(directory, join(archive, 'package'), { recursive: true });
    const tarball = execFileSync('tar', ['-czf', '-', '-C', archive, 'package']);
    const url = `${registry}/${name}/-/${name.split('/')[1]}-${version}.tgz`;
    tarballs.set(url, tarball);
    const link = join(app, 'node_modules', name);
    mkdirSync(dirname(link), { recursive: true });
    symlinkSync(directory, link, 'dir');
    return { name, version, url, integrity: `sha512-${createHash('sha512').update(tarball).digest('base64')}` };
  });
  const provenance = { kind: 'published-registry-package', registry, acornRevision: 'a'.repeat(40),
    releaseWorkflow: 'https://github.com/esconsulting-io/agentflow-ui-neutral/actions/runs/123' };
  const manifest = { dependencies: Object.fromEntries(names.map(name => [name, version])), pnpm: {} };
  const workspace: Json = {};
  const lock = {
    importers: { [importer]: { dependencies: Object.fromEntries(names.map(name => [name, { specifier: version, version }])) } },
    packages: Object.fromEntries(records.map(({ name, url, integrity }) => [`${name}@${version}`, { resolution: { integrity, tarball: url } }])),
    snapshots: {} as Json,
  };
  write(join(app, 'docs/workflows/chat-ui-package-candidate.json'), JSON.stringify({ ...provenance, packages: records }));
  write(join(app, 'docs/workflows/acorn-lint-candidate.json'), JSON.stringify({ ...provenance, ...records[5] }));
  const save = () => {
    write(join(root, 'package.json'), JSON.stringify({ private: true }));
    write(join(app, 'package.json'), JSON.stringify(manifest));
    write(join(root, 'pnpm-workspace.yaml'), JSON.stringify(workspace));
    write(join(root, 'pnpm-lock.yaml'), JSON.stringify(lock));
  };
  save();
  return { root, app, manifest, workspace, lock, tarballs, save, installedFile: (name, file = 'dist/index.js') => join(store(name), file) };
}

const release = (c: Consumer) => checkAcornRelease(c.app, { lockfile: true });
const installed = (c: Consumer) => checkInstalledAcorn(c.app, {
  fetchTarball: (url: string) => Promise.resolve(Buffer.from(c.tarballs.get(url) ?? assert.fail(`Unexpected download: ${url}`))),
});

for (const importer of ['.', 'web']) {
  const place = importer === '.' ? 'at a repository root' : 'in a subdirectory';

  test(`a clean Acorn install passes ${place}, including patches to other packages`, async t => {
    const c = consumer(t, importer);
    c.manifest.pnpm.patchedDependencies = { 'left-pad@1.3.0': 'patches/left-pad.patch', acorn: 'patches/acorn@8.15.0.patch' };
    c.workspace.patchedDependencies = c.lock.patchedDependencies = c.manifest.pnpm.patchedDependencies;
    c.lock.snapshots[`${core}@${version}(left-pad@1.3.0(patch_hash=abc))`] = {};
    for (const name of ['left-pad', 'acorn@8.15.0']) write(join(c.app, `patches/${name}.patch`), 'diff --git a/index.js b/index.js\n');
    write(c.installedFile(elements, 'node_modules/.bin/tool'), '#!/bin/sh\n');
    c.save();
    assert.deepEqual(await release(c), { version, packages: names.length });
    assert.deepEqual(await installed(c), { directories: names.length, packages: names.map(name => `${name}@${version}`).sort() });
  });

  const routes: Record<string, (c: Consumer) => void> = {
    'package.json patchedDependencies': c => { c.manifest.pnpm.patchedDependencies = { [`${elements}@${version}`]: 'patches/elements.patch' }; },
    'package.json patchedDependencies without a version': c => { c.manifest.pnpm.patchedDependencies = { [elements]: 'patches/elements.patch' }; },
    'pnpm-workspace.yaml patchedDependencies': c => { c.workspace.patchedDependencies = { [`${elements}@${version}`]: 'patches/elements.patch' }; },
    'lockfile patchedDependencies': c => { c.lock.patchedDependencies = { [`${elements}@${version}`]: { hash: 'abc', path: 'patches/elements.patch' } }; },
    'lockfile patched snapshot': c => { c.lock.snapshots[`${elements}@${version}(patch_hash=abc)(vue@3.5.45)`] = {}; },
    'lockfile hook checksum': c => { c.lock.pnpmfileChecksum = 'sha256-abc'; },
    'workspace hook setting': c => { c.workspace.pnpmfile = 'scripts/hooks.cjs'; },
    'workspace config dependency': c => { c.workspace.configDependencies = { 'pnpm-plugin-local': '1.0.0' }; },
    'app .npmrc hook setting': c => write(join(c.app, '.npmrc'), 'always-auth=true\npnpmfile = scripts/hooks.cjs\n'),
    'lockfile root .npmrc hook setting': c => write(join(c.root, '.npmrc'), 'global-pnpmfile=scripts/hooks.cjs\n'),
    'app .pnpmfile.cjs': c => write(join(c.app, '.pnpmfile.cjs'), 'module.exports = {};\n'),
    'lockfile root .pnpmfile.mjs': c => write(join(c.root, '.pnpmfile.mjs'), 'export const hooks = {};\n'),
    'patch file in pnpm naming': c => write(join(c.app, 'patches/@es-agentflow__acorn-ui-elements@1.2.3.patch'), ''),
    'patch file in the former naming': c => write(join(c.app, 'patches/acorn-vue-item-management.patch'), ''),
    'patch file in the lockfile root': c => write(join(c.root, 'patches/acorn-elements-standalone.patch'), ''),
    'renamed patch file that targets Acorn': c => write(join(c.app, 'tools/fix.diff'), '--- a/node_modules/@es-agentflow/acorn-ui-vue/dist/index.js\n'),
  };
  for (const [route, change] of Object.entries(routes)) {
    test(`the release check rejects ${route} ${place}`, async t => {
      const c = consumer(t, importer);
      change(c); c.save();
      await assert.rejects(release(c), source);
    });
  }

  const rewrites: Record<string, (c: Consumer) => void> = {
    edited: c => writeFileSync(c.installedFile(elements), 'export const name = "edited";\n'),
    added: c => write(c.installedFile(elements, 'dist/extra.js'), ''),
    removed: c => rmSync(c.installedFile(elements)),
    nested: c => write(c.installedFile(elements, 'node_modules/@es-agentflow/acorn-ui-core/index.js'), ''),
    linked: c => {
      const source = join(c.root, 'checkout/elements'), link = join(c.app, 'node_modules', elements);
      cpSync(dirname(c.installedFile(elements, 'package.json')), source, { recursive: true });
      writeFileSync(join(source, 'dist/index.js'), 'export const name = "checkout";\n');
      rmSync(link); symlinkSync(source, link, 'dir');
    },
  };
  for (const [kind, change] of Object.entries(rewrites)) {
    test(`the installed check rejects ${kind} Acorn files ${place}`, async t => {
      const c = consumer(t, importer);
      change(c);
      assert.deepEqual(await release(c), { version, packages: names.length });
      await assert.rejects(installed(c), source);
    });
  }
}

test('the installed check rejects a missing package, an unlocked version and an archive that fails its integrity', async t => {
  const missing = consumer(t, '.');
  rmSync(join(missing.app, 'node_modules', elements));
  await assert.rejects(installed(missing), /is not installed/);
  const unlocked = consumer(t, '.');
  writeFileSync(unlocked.installedFile(elements, 'package.json'), JSON.stringify({ name: elements, version: '9.9.9' }));
  await assert.rejects(installed(unlocked), source);
  const replaced = consumer(t, '.');
  for (const url of replaced.tarballs.keys()) replaced.tarballs.set(url, Buffer.from('replaced'));
  await assert.rejects(installed(replaced), /does not match the lockfile integrity/);
});

test('linking a local Acorn checkout leaves nothing to commit and cannot pass the installed check', async t => {
  const c = consumer(t, '.'), checkout = realpathSync(mkdtempSync(join(tmpdir(), 'acorn-checkout-')));
  t.after(() => rmSync(checkout, { recursive: true, force: true }));
  write(join(checkout, 'pnpm-workspace.yaml'), '');
  for (const name of names) {
    const directory = join(checkout, 'packages', name.split('acorn-ui-')[1]);
    if (name.endsWith('-map-geography')) write(join(directory, 'manifest.json'), '{}');
    write(join(directory, 'package.json'), JSON.stringify({ name: name.replace('@es-agentflow/', '@esconsulting-io/'), version }));
    write(join(directory, 'dist/index.js'), 'export const name = "checkout";\n');
  }
  for (const file of ['.gitignore', 'scripts/acorn-link.mjs']) {
    write(join(c.app, file), readFileSync(new URL(`../${file}`, import.meta.url), 'utf8'));
  }
  const git = (...args: string[]) => execFileSync('git', ['-c', 'user.name=Test', '-c', 'user.email=test@example.com', ...args], { cwd: c.app, encoding: 'utf8' });
  git('init', '-q'); git('add', '-A'); git('commit', '-qm', 'before linking');
  await installed(c);
  execFileSync(process.execPath, ['scripts/acorn-link.mjs', 'link'], { cwd: c.app, env: { ...process.env, ACORN_UI_DIR: checkout } });
  assert.equal(realpathSync(join(c.app, 'node_modules', elements)), join(checkout, 'packages/elements'));
  assert.equal(git('status', '--porcelain'), '');
  await assert.rejects(installed(c), source);
});

test('every dependency install compares Acorn with the registry before the app is used', () => {
  const yaml = (path: string) => load(readFileSync(new URL(`../../${path}`, import.meta.url), 'utf8')) as
    { runs: { steps: { run?: string }[] }; jobs: Record<string, { steps: { run?: string }[] }> };
  const commands = yaml('.github/actions/install-web-dependencies/action.yml').runs.steps.map(step => step.run);
  assert.ok(commands.indexOf('node scripts/ci/acorn-installed.mjs') > commands.indexOf('pnpm install --frozen-lockfile'));
  const build = yaml('.github/workflows/web-deploy-dev.yml').jobs['build-worker'].steps.map(step => step.run);
  assert.ok(build.indexOf('node scripts/ci/acorn-installed.mjs') > build.indexOf('pnpm build'));
  assert.match(readFileSync(new URL('../scripts/ci/checks.mjs', import.meta.url), 'utf8'), /'scripts\/ci\/acorn-installed\.mjs'/);
});
