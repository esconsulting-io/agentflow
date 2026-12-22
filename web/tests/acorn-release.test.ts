import test from 'node:test';
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { spawnSync } from 'node:child_process';
import { load } from 'js-yaml';
import { checkAcornRelease, rejectAcornRewrites, validateAcornLock, validateAcornManifest } from '../scripts/ci/acorn-release.mjs';

const agentflow = '@es-agentflow/acorn-ui-agentflow', core = '@es-agentflow/acorn-ui-core', lint = '@es-agentflow/acorn-ui-lint';
type Provenance = { kind: string; registry: string; acornRevision: string; releaseWorkflow: string };
type PackageRecord = { name: string; version: string; integrity: string; archive?: string };
type LockEntry = { specifier: string; version: string };
type Fixture = {
  manifest: { dependencies: Record<string, string>; devDependencies: Record<string, string>; pnpm: { overrides: Record<string, string> } };
  workspace: { overrides?: Record<string, string> };
  lock: { overrides?: Record<string, string>; importers: Record<string, { dependencies: Record<string, LockEntry>; devDependencies: Record<string, LockEntry> }>;
    packages: Record<string, { resolution: { integrity?: string; tarball?: string; type?: string } }> };
  runtime: Provenance & { packages: PackageRecord[] };
  lintRecord: Provenance & PackageRecord;
};
type Step = { run?: string; uses?: string; if?: string };
type Workflow = { runs: { steps: Step[] }; jobs: Record<string, { steps: Step[] }> };
const npmTarball = (name: string, version: string) => `https://registry.npmjs.org/${name}/-/${name.split('/')[1]}-${version}.tgz`;
function fixture(version = '1.2.3-canary.1'): Fixture {
  const names = [agentflow, core, lint];
  const records = names.map(name => ({ name, version, integrity: 'sha512-' + createHash('sha512').update(name).digest('base64') }));
  const provenance = { kind: 'published-registry-package', registry: 'https://registry.npmjs.org',
    acornRevision: 'a'.repeat(40), releaseWorkflow: 'https://github.com/esconsulting-io/agentflow-ui-neutral/actions/runs/123' };
  const manifest = { dependencies: { [agentflow]: version, [core]: version, xlsx: 'https://cdn.sheetjs.com/xlsx.tgz' },
    devDependencies: { [lint]: version }, pnpm: { overrides: { [core]: version } } };
  const dependencies = Object.fromEntries(names.slice(0,2).map(name => [name, { specifier: version, version: version + '(vue@3.5.45)' }]));
  const lock = { overrides: { [core]: version }, importers: { '.': { dependencies, devDependencies: { [lint]: { specifier: version, version } } } },
    packages: Object.fromEntries(records.map(record => [record.name + '@' + version,
      { resolution: { integrity: record.integrity } }])) };
  return { manifest, workspace: {}, lock, runtime: { ...provenance, packages: records }, lintRecord: { ...provenance, ...records[2] } };
}
const check = (f: Fixture) => validateAcornLock(f.manifest, f.workspace, f.lock, f.runtime, f.lintRecord);

test('npmjs lockfile entries pass with or without the canonical tarball, which pnpm omits for registry.npmjs.org', () => {
  const f = fixture();
  assert.deepEqual(check(f), { version: '1.2.3-canary.1', packages: 3 });
  f.lock.packages[agentflow + '@1.2.3-canary.1'].resolution.tarball = npmTarball(agentflow, '1.2.3-canary.1');
  assert.deepEqual(check(f), { version: '1.2.3-canary.1', packages: 3 });
});

test('npm settings cannot send Acorn or the default registry anywhere but npmjs', t => {
  const root = mkdtempSync(join(tmpdir(), 'acorn-registry-'));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const f = fixture();
  writeFileSync(join(root, 'package.json'), JSON.stringify(f.manifest));
  for (const settings of ['@es-agentflow:registry=https://registry.npmjs.org/\n', 'registry=https://registry.npmjs.org\n@other:registry=https://npm.pkg.github.com\n']) {
    writeFileSync(join(root, '.npmrc'), settings);
    assert.doesNotThrow(() => rejectAcornRewrites(root), settings);
  }
  for (const settings of ['@es-agentflow:registry=https://npm.pkg.github.com\n', 'registry=https://mirror.example.com/npm/\n']) {
    writeFileSync(join(root, '.npmrc'), settings);
    assert.throws(() => rejectAcornRewrites(root), /installs only from https:\/\/registry\.npmjs\.org/, settings);
  }
});

test('a generated monorepo validates its actual workspace importer, integrity and root overrides', async t => {
  const root = mkdtempSync(join(tmpdir(), 'acorn-monorepo-release-'));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const app = join(root, 'apps/web'), records = join(app, 'docs/workflows');
  mkdirSync(records, { recursive: true });
  const f = fixture(), version = f.manifest.dependencies[core];
  const rootManifest: { private: boolean; pnpm: { overrides: Record<string, string> } } = { private: true, pnpm: { overrides: { [core]: version } } };
  writeFileSync(join(root, 'package.json'), JSON.stringify(rootManifest));
  writeFileSync(join(root, 'pnpm-workspace.yaml'), JSON.stringify({ packages: ['apps/web'] }));
  writeFileSync(join(app, 'package.json'), JSON.stringify(f.manifest));
  writeFileSync(join(records, 'chat-ui-package-candidate.json'), JSON.stringify(f.runtime));
  writeFileSync(join(records, 'acorn-lint-candidate.json'), JSON.stringify(f.lintRecord));
  f.lock.importers['apps/web'] = f.lock.importers['.'];
  f.lock.importers['.'] = { dependencies: {}, devDependencies: {} };
  const lockPath = join(root, 'pnpm-lock.yaml');
  writeFileSync(lockPath, JSON.stringify(f.lock));
  assert.deepEqual(await checkAcornRelease(app, { lockfile: true }), { version, packages: 3 });
  f.lock.packages[core + '@' + version].resolution.integrity = 'sha512-wrong';
  writeFileSync(lockPath, JSON.stringify(f.lock));
  await assert.rejects(checkAcornRelease(app, { lockfile: true }), /integrity/);
  rootManifest.pnpm.overrides[core] = 'file:../source';
  writeFileSync(join(root, 'package.json'), JSON.stringify(rootManifest));
  await assert.rejects(checkAcornRelease(app, { lockfile: true }), /override/);
});

test('coordinated stable and exact prereleases accept registry locks alongside unrelated dependencies', () => {
  for (const version of ['1.2.3', '1.2.3-canary.1', '0.0.0-alpha.12']) {
    assert.deepEqual(check(fixture(version)), { version, packages: 3 });
  }
});

test('normal Acorn adoption refuses the original local archive and other non-release references before installation', () => {
  for (const version of ['file:.acorn-integration/tarballs/agentflow.tgz', 'file:../acorn', 'link:../acorn', 'workspace:*',
    'github:esconsulting-io/agentflow-ui-neutral#abcdef', 'https://example.com/acorn.tgz', 'npm:other-package@1.2.3',
    'canary', 'latest', '^1.2.3', '~1.2.3', '1.2', '*', '01.2.3', '1.2.3-canary.01']) {
    const f = fixture(); f.manifest.dependencies[agentflow] = version;
    assert.throws(() => validateAcornManifest(f.manifest), /exact published registry version/);
  }
  const mixed = fixture(); mixed.manifest.devDependencies[lint] = '1.2.4';
  assert.throws(() => validateAcornManifest(mixed.manifest), /coordinated/);
});

test('source or mismatched Acorn overrides cannot bypass release dependencies', () => {
  for (const location of ['manifest', 'workspace', 'lock'] as const) {
    const f = fixture();
    const overrides = location === 'manifest' ? f.manifest.pnpm.overrides : (f[location].overrides = {});
    overrides['some-parent>' + core] = 'file:../acorn';
    assert.throws(() => check(f), /override/);
  }
});

test('registry-looking manifest pins cannot hide local, foreign, mixed or stale Acorn lockfile resolutions', () => {
  for (const mutate of [
    (f: Fixture) => { f.lock.importers['.'].dependencies[agentflow].specifier = 'file:agentflow.tgz'; },
    (f: Fixture) => { f.lock.importers['.'].dependencies[agentflow].version = 'file:agentflow.tgz'; },
    (f: Fixture) => { f.lock.packages[agentflow + '@1.2.3-canary.1'].resolution.integrity = 'sha512-wrong'; },
    (f: Fixture) => { f.lock.packages[agentflow + '@1.2.3-canary.1'].resolution.tarball = 'file:agentflow.tgz'; },
    (f: Fixture) => { f.lock.packages[agentflow + '@1.2.3-canary.1'].resolution.tarball = 'https://example.com/agentflow.tgz'; },
    (f: Fixture) => { f.lock.packages[agentflow + '@1.2.3-canary.1'].resolution.tarball = npmTarball(agentflow, '1.2.2'); },
    (f: Fixture) => { f.lock.packages[agentflow + '@1.2.3-canary.1'].resolution.tarball = `https://npm.pkg.github.com/download/${agentflow}/1.2.3-canary.1/archive`; },
    (f: Fixture) => { f.lock.packages[agentflow + '@1.2.3-canary.1'].resolution.tarball = npmTarball(agentflow, '1.2.3-canary.1').replace('https://', 'https://user:token@'); },
    (f: Fixture) => { f.lock.packages[agentflow + '@1.2.3-canary.1'].resolution.tarball = npmTarball(agentflow, '1.2.3-canary.1') + '?mirror=1'; },
    (f: Fixture) => { f.lock.packages[agentflow + '@1.2.3-canary.1'].resolution.type = 'directory'; },
    (f: Fixture) => { f.lock.packages[core + '@1.2.2'] = f.lock.packages[core + '@1.2.3-canary.1']; },
    (f: Fixture) => { delete f.lock.packages[core + '@1.2.3-canary.1']; },
    (f: Fixture) => { f.lock.packages['@useagentflow/sdk@3.0.0'] = { resolution: {} }; },
  ]) {
    const f = fixture(); mutate(f);
    assert.throws(() => check(f), /lockfile/);
  }
});

test('unpublished or inconsistent publication receipts cannot authorize a consumer release', () => {
  for (const mutate of [
    (f: Fixture) => { f.runtime.kind = 'unpublished-source-candidate'; },
    (f: Fixture) => { f.runtime.releaseWorkflow = ''; },
    (f: Fixture) => { f.runtime.acornRevision = 'main'; },
    (f: Fixture) => { f.runtime.packages[0].version = '1.2.2'; },
    (f: Fixture) => { f.runtime.packages[0].archive = '.acorn-integration/tarballs/agentflow.tgz'; },
    (f: Fixture) => { f.lintRecord.integrity = 'sha512-wrong'; },
    (f: Fixture) => { f.lintRecord.acornRevision = 'b'.repeat(40); },
    (f: Fixture) => { f.lintRecord.releaseWorkflow = 'https://github.com/esconsulting-io/agentflow-ui-neutral/actions/runs/124'; },
    (f: Fixture) => { f.runtime.registry = 'https://npm.pkg.github.com'; f.lintRecord.registry = 'https://npm.pkg.github.com'; },
  ]) {
    const f = fixture(); mutate(f);
    assert.throws(() => check(f), /release record|published registry|disagree/);
  }
});

test('the pre-install CLI rejects source adoption in an empty checkout without requiring installed tools', t => {
  const root = mkdtempSync(join(tmpdir(), 'acorn-release-preinstall-'));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const script = new URL('../scripts/ci/acorn-release.mjs', import.meta.url).pathname;
  const f = fixture();
  writeFileSync(join(root, 'package.json'), JSON.stringify(f.manifest));
  assert.equal(spawnSync(process.execPath, [script], { cwd: root }).status, 0);
  f.manifest.dependencies[agentflow] = 'file:.acorn-integration/tarballs/agentflow.tgz';
  writeFileSync(join(root, 'package.json'), JSON.stringify(f.manifest));
  const result = spawnSync(process.execPath, [script], { cwd: root, encoding:'utf8' });
  assert.notEqual(result.status, 0);
  assert.match(result.stderr, /exact published registry version/);
});

test('normal workflows enforce registry consumption while the explicit source integration cannot deploy', () => {
  const scripts = JSON.parse(readFileSync(new URL('../package.json', import.meta.url), 'utf8')).scripts;
  assert.ok(scripts.deploy.indexOf('pnpm acorn:check-release') >= 0 && scripts.deploy.indexOf('pnpm acorn:check-release') < scripts.deploy.indexOf('wrangler deploy'));
  const yaml = (path: string) => load(readFileSync(new URL('../../' + path, import.meta.url), 'utf8')) as Workflow;
  const installer = yaml('.github/actions/install-web-dependencies/action.yml').runs.steps;
  const preflight = installer.findIndex(step => step.run === 'node scripts/ci/acorn-release.mjs');
  const cache = installer.findIndex(step => step.uses === 'actions/cache@v4');
  const install = installer.findIndex(step => step.run === 'pnpm install --frozen-lockfile');
  const lock = installer.findIndex(step => step.run === 'node scripts/ci/acorn-release.mjs --lockfile');
  assert.ok(preflight >= 0 && preflight < cache && cache < install && install < lock);
  for (const file of ['web-deploy-dev', 'web-ci', 'web-responsive-nightly']) {
    const workflow = yaml(`.github/workflows/${file}.yml`);
    const steps = Object.values(workflow.jobs).flatMap(job => job.steps ?? []);
    assert.ok(steps.some(step => step.uses === './.github/actions/install-web-dependencies'));
    assert.ok(!JSON.stringify(workflow).includes('prepare-acorn-candidate'));
    assert.ok(!JSON.stringify(workflow).includes('ACORN_REPOSITORY_READ_TOKEN'));
  }
  const deploy = yaml('.github/workflows/web-deploy-dev.yml').jobs.deploy.steps;
  const guard = deploy.findIndex(step => step.run === 'node scripts/ci/acorn-release.mjs --lockfile');
  const publish = deploy.findIndex(step => step.run?.includes('wrangler deploy'));
  assert.ok(guard >= 0 && guard < publish);
  assert.equal(deploy[guard].if, deploy[publish].if);
  assert.ok(!existsSync(new URL('../../.github/workflows/acorn-integration.yml', import.meta.url)));
});
